"""Repository pattern: all raw DB access lives here, behind small,
purpose-built async methods. Routers and the usage policy layer never issue
SQLAlchemy queries directly — they call these methods.

This is also the layer that makes cross-tenant isolation structural rather
than a matter of remembering to filter: every sandbox-session lookup method
takes `account_id` and folds it directly into the WHERE clause, so it is not
possible to fetch or mutate a row by id alone. See `get_session_for_account`
and `list_sessions_for_account` below.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from boxxkite.audit import GENESIS_HASH, compute_row_hash

from .audit_chain import canonical_started_at
from .audit_chain_lock import get_exec_log_chain_lock
from .config import settings
from .memory_embeddings import MemoryVectorStore
from .memory_engine import (
    ExtractedMemory,
    dedupe_strings,
    extract_memories,
    jaccard_similarity,
    named_entity_phrases,
    relation_type,
)
from .memory_retrieval import (
    EmbeddingProvider,
    RerankerProvider,
    merge_live_and_expanded_results,
    graph_link_phrases,
    meaningful_tokens,
    query_requests_history,
    query_requires_graph,
    query_variants,
    retrieve_memories,
)
from .models_orm import (
    Account,
    AdminAccessLog,
    ApiKey,
    EmailVerificationToken,
    ExecLogEntry,
    McpConnection,
    MemoryEmbedding,
    MemoryRecord,
    MemoryRelation,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthToken,
    PasswordResetToken,
    RefreshToken,
    RevokedPreviewToken,
    SandboxImage,
    SandboxSession,
    SandboxVolume,
    Secret,
    Snapshot,
    WebhookDelivery,
    WebhookSubscription,
    _new_uuid,
)


logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _normalize_email(email: str) -> str:
    return email.strip().lower()


class AccountRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, *, email: str, password_hash: str) -> Account:
        # Normalize case here (not just in get_by_email) so the DB's unique
        # index on `email` actually enforces one account per mailbox --
        # most mail systems treat `User@example.com`/`user@example.com` as
        # the same address, and the exact-string unique constraint alone
        # doesn't catch that.
        account = Account(email=_normalize_email(email), password_hash=password_hash)
        self.db.add(account)
        await self.db.commit()
        await self.db.refresh(account)
        return account

    async def create_social(
        self, *, email: str, github_id: str | None = None, google_id: str | None = None
    ) -> Account:
        """Auto-register a new account from a GitHub/Google login with no
        password set (docs/MCP-OAUTH-AND-SOCIAL-LOGIN-DESIGN.md §4). Callers
        must have already checked `get_by_email`/`get_by_github_id`/
        `get_by_google_id` to rule out the account-takeover-by-email-match
        case -- this method itself does not re-check, so it must only be
        called from the "no existing account at all" branch."""
        account = Account(
            email=_normalize_email(email), password_hash=None, github_id=github_id, google_id=google_id
        )
        self.db.add(account)
        await self.db.commit()
        await self.db.refresh(account)
        return account

    async def get_by_email(self, email: str) -> Account | None:
        result = await self.db.execute(select(Account).where(Account.email == _normalize_email(email)))
        return result.scalar_one_or_none()

    async def get_by_id(self, account_id: str) -> Account | None:
        result = await self.db.execute(select(Account).where(Account.id == account_id))
        return result.scalar_one_or_none()

    async def get_by_github_id(self, github_id: str) -> Account | None:
        result = await self.db.execute(select(Account).where(Account.github_id == github_id))
        return result.scalar_one_or_none()

    async def get_by_google_id(self, google_id: str) -> Account | None:
        result = await self.db.execute(select(Account).where(Account.google_id == google_id))
        return result.scalar_one_or_none()

    async def get_by_sso_subject_id(self, sso_provider_user_id: str) -> Account | None:
        result = await self.db.execute(
            select(Account).where(Account.sso_provider_user_id == sso_provider_user_id)
        )
        return result.scalar_one_or_none()

    async def create_sso(
        self,
        *,
        email: str,
        sso_provider_user_id: str,
        sso_organization_id: str | None = None,
        sso_connection_id: str | None = None,
    ) -> Account:
        """Auto-register a new account from an enterprise SSO login with no
        password set (docs/ENTERPRISE-SSO-DESIGN.md §5). Same contract as
        `create_social` -- callers must have already checked `get_by_email`/
        `get_by_sso_subject_id` to rule out the account-takeover-by-email-match
        case; this method does not re-check."""
        account = Account(
            email=_normalize_email(email),
            password_hash=None,
            sso_provider_user_id=sso_provider_user_id,
            sso_organization_id=sso_organization_id,
            sso_connection_id=sso_connection_id,
        )
        self.db.add(account)
        await self.db.commit()
        await self.db.refresh(account)
        return account

    async def link_provider_identity(
        self, account: Account, *, github_id: str | None = None, google_id: str | None = None
    ) -> Account:
        """Links a verified GitHub/Google identity onto an existing account
        matched by email (routers/social_login.py's `_resolve_or_create_account`).
        Safe specifically because the caller only reaches here after the
        provider itself reports the email as verified for this identity --
        proof of current inbox control, the same proof password-reset flows
        rely on -- not just a claimed value an attacker could supply."""
        if github_id is not None:
            account.github_id = github_id
        if google_id is not None:
            account.google_id = google_id
        await self.db.commit()
        await self.db.refresh(account)
        return account

    async def update_password(self, *, account_id: str, password_hash: str) -> None:
        """Used by POST /v1/auth/password-reset/confirm. Does not touch
        anything else on the row -- the caller is separately responsible
        for invalidating outstanding refresh/reset tokens (see
        routers/auth.py)."""
        result = await self.db.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one_or_none()
        if account is not None:
            account.password_hash = password_hash
            await self.db.commit()

    async def mark_email_verified(self, account_id: str) -> None:
        result = await self.db.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one_or_none()
        if account is not None and account.email_verified_at is None:
            account.email_verified_at = _utcnow()
            await self.db.commit()

    # ── SCIM 2.0 provisioning via WorkOS Directory Sync (Phase 2 of issue
    # #126, docs/ENTERPRISE-SSO-DESIGN.md) -- routers/scim.py is the only
    # caller of everything below. ────────────────────────────────────────
    async def get_by_scim_directory_user_id(self, scim_directory_user_id: str) -> Account | None:
        result = await self.db.execute(
            select(Account).where(Account.scim_directory_user_id == scim_directory_user_id)
        )
        return result.scalar_one_or_none()

    async def create_scim(
        self, *, email: str, scim_directory_user_id: str, sso_organization_id: str | None = None
    ) -> Account:
        """Auto-register a new account "shell" from a `dsync.user.created`/
        `dsync.user.updated` webhook event, with no password set -- same
        contract as `create_sso`/`create_social`: the caller
        (routers/scim.py) must have already checked `get_by_email` to rule
        out the account-takeover-by-email-match case; this method does not
        re-check. Deliberately does NOT set `sso_provider_user_id` -- that
        column is only ever set by an actual interactive SSO login (Phase
        1), never by SCIM alone (see Account's own docstring on why the two
        WorkOS identifiers are kept distinct)."""
        account = Account(
            email=_normalize_email(email),
            password_hash=None,
            scim_directory_user_id=scim_directory_user_id,
            sso_organization_id=sso_organization_id,
        )
        self.db.add(account)
        await self.db.commit()
        await self.db.refresh(account)
        return account

    async def update_scim_profile(
        self, *, account_id: str, email: str, sso_organization_id: str | None
    ) -> None:
        """Applies a `dsync.user.updated` event's email/organization to an
        already-linked account. Conflict-safe on email: if the directory's
        new email now collides with a DIFFERENT existing account, this
        leaves the stored email untouched rather than raising or silently
        reassigning it -- a webhook handler has no browser to show a 409
        to, and letting one account's directory update silently steal
        another account's email would be a real cross-account bug, not
        just a cosmetic one."""
        result = await self.db.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one_or_none()
        if account is None:
            return
        normalized_email = _normalize_email(email)
        if normalized_email != account.email:
            conflict = await self.get_by_email(normalized_email)
            if conflict is None or conflict.id == account.id:
                account.email = normalized_email
        if sso_organization_id and sso_organization_id != account.sso_organization_id:
            account.sso_organization_id = sso_organization_id
        await self.db.commit()

    async def mark_scim_deactivated(self, account_id: str) -> None:
        """Sets `scim_deactivated_at` if not already set -- idempotent, so a
        redelivered/duplicate webhook event is a harmless no-op rather than
        overwriting an earlier, more accurate deactivation timestamp."""
        result = await self.db.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one_or_none()
        if account is not None and account.scim_deactivated_at is None:
            account.scim_deactivated_at = _utcnow()
            await self.db.commit()

    async def mark_scim_reactivated(self, account_id: str) -> None:
        """Clears `scim_deactivated_at` when a `dsync.user.updated` event
        reports the directory user is active again (an IT admin
        re-enabling someone they'd previously suspended) -- symmetric with
        `mark_scim_deactivated` above."""
        result = await self.db.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one_or_none()
        if account is not None and account.scim_deactivated_at is not None:
            account.scim_deactivated_at = None
            await self.db.commit()

    async def link_sso_identity(
        self,
        *,
        account_id: str,
        sso_provider_user_id: str,
        sso_organization_id: str | None,
        sso_connection_id: str | None,
    ) -> Account:
        """Attaches an interactive SSO identity to an account that was
        previously only SCIM-provisioned (routers/enterprise_sso.py's
        `_resolve_or_create_account` -- see that function's docstring for
        why an email match is trusted to auto-link ONLY in this specific
        case, unlike the GitHub/Google/generic-SSO email-collision
        refusal). Only ever called against an account this codebase has
        already verified has no password/github_id/google_id and a non-null
        `scim_directory_user_id` -- this method itself does not re-check."""
        result = await self.db.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one_or_none()
        if account is None:
            raise ValueError(f"link_sso_identity: no account with id {account_id!r}")
        account.sso_provider_user_id = sso_provider_user_id
        if sso_organization_id:
            account.sso_organization_id = sso_organization_id
        if sso_connection_id:
            account.sso_connection_id = sso_connection_id
        await self.db.commit()
        await self.db.refresh(account)
        return account

    async def count_total(self) -> int:
        """Total account count -- backs the admin cluster-metrics endpoint's
        `total_accounts` field (docs/ADMIN-ROLE-DESIGN.md). No account_id
        scoping by design: this method is only ever called from the
        admin-gated route, never a normal account-scoped one."""
        result = await self.db.execute(select(func.count()).select_from(Account))
        return int(result.scalar_one())

    async def list_all(self, *, limit: int, offset: int) -> list[Account]:
        """Unscoped, paginated account listing -- ONLY for the admin
        cluster-metrics endpoint's per-account breakdown
        (docs/ADMIN-ROLE-DESIGN.md). Every other AccountRepository method
        above is single-row lookup by id/email; this is the one
        deliberate, admin-route-only exception to "never list across
        accounts," the same kind of narrow exception
        `SandboxSessionRepository.get_by_id_unscoped` already documents for
        its own callers."""
        result = await self.db.execute(
            select(Account).order_by(Account.created_at).limit(limit).offset(offset)
        )
        return list(result.scalars().all())


class ApiKeyRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self, *, account_id: str, name: str, prefix: str, key_hash: str, role: str = "admin"
    ) -> ApiKey:
        key = ApiKey(account_id=account_id, name=name, prefix=prefix, key_hash=key_hash, role=role)
        self.db.add(key)
        await self.db.commit()
        await self.db.refresh(key)
        return key

    async def list_for_account(self, account_id: str) -> list[ApiKey]:
        result = await self.db.execute(
            select(ApiKey).where(ApiKey.account_id == account_id).order_by(ApiKey.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_active_by_hash(self, key_hash: str) -> ApiKey | None:
        """Look up a non-revoked key by its hash. Used on every API-key-authenticated request."""
        result = await self.db.execute(
            select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.revoked_at.is_(None))
        )
        return result.scalar_one_or_none()

    async def touch_last_used(self, key_id: str) -> None:
        """Stamp last_used_at = now on successful authentication. Best-effort
        bookkeeping -- callers should not fail the request if this fails."""
        result = await self.db.execute(select(ApiKey).where(ApiKey.id == key_id))
        key = result.scalar_one_or_none()
        if key is not None:
            key.last_used_at = _utcnow()
            await self.db.commit()

    async def get_by_id_for_account(self, *, key_id: str, account_id: str) -> ApiKey | None:
        """Fetch a key by id, scoped to `account_id` -- used to recover a
        takeover token's minting key's display `name` (GitHub issue #132
        design doc §5/§9 audit-identity threading) without trusting a raw
        `api_key_id` claim alone: a token forged/tampered to reference
        another account's key id simply finds nothing here, same structural
        cross-tenant guarantee `revoke` below already provides."""
        result = await self.db.execute(
            select(ApiKey).where(ApiKey.id == key_id, ApiKey.account_id == account_id)
        )
        return result.scalar_one_or_none()

    async def revoke(self, *, account_id: str, key_id: str) -> bool:
        """Revoke a key, scoped to account_id — an account can only revoke its own keys."""
        result = await self.db.execute(
            select(ApiKey).where(ApiKey.id == key_id, ApiKey.account_id == account_id)
        )
        key = result.scalar_one_or_none()
        if key is None or key.revoked_at is not None:
            return False
        key.revoked_at = _utcnow()
        await self.db.commit()
        return True


class SandboxSessionRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        session_id: str,
        account_id: str,
        pod_name: str | None,
        label: str | None = None,
        size: str | None = None,
        storage_gb: float | None = None,
        image_id: str | None = None,
        secret_names: list[str] | None = None,
        volume_mounts: dict[str, str] | None = None,
        mcp_connection_names: list[str] | None = None,
        gpu_count: int | None = None,
    ) -> SandboxSession:
        row = SandboxSession(
            id=session_id,
            account_id=account_id,
            pod_name=pod_name,
            label=label,
            size=size,
            storage_gb=storage_gb,
            image_id=image_id,
            secret_names=secret_names,
            volume_mounts=volume_mounts,
            mcp_connection_names=mcp_connection_names,
            gpu_count=gpu_count,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def delete_row(self, session_id: str) -> None:
        """Hard-delete a bookkeeping row (used to roll back a failed create)."""
        result = await self.db.execute(select(SandboxSession).where(SandboxSession.id == session_id))
        row = result.scalar_one_or_none()
        if row is not None:
            await self.db.delete(row)
            await self.db.commit()

    async def set_pod_name(self, session_id: str, pod_name: str | None) -> None:
        """Fill in the real pod_name once SandboxManager.create_session()
        returns -- used by the reserve-then-create pattern in
        UsagePolicy.create_session, where the row is inserted with
        pod_name=None to reserve a concurrency-limit slot *before* the slow
        K8s call runs, then updated after."""
        result = await self.db.execute(select(SandboxSession).where(SandboxSession.id == session_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.pod_name = pod_name
            await self.db.commit()

    async def get_for_account(self, *, session_id: str, account_id: str) -> SandboxSession | None:
        """Fetch a session scoped to account_id. Returns None for sessions
        owned by a different account — the caller cannot distinguish
        "doesn't exist" from "belongs to someone else", which is exactly the
        structural cross-tenant guarantee this table needs to provide."""
        result = await self.db.execute(
            select(SandboxSession).where(
                SandboxSession.id == session_id, SandboxSession.account_id == account_id
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id_unscoped(self, session_id: str) -> SandboxSession | None:
        """Fetch a session by id alone, with NO account_id scoping.

        This is a deliberate, narrow exception to this module's own
        docstring guarantee ("not possible to fetch or mutate a row by id
        alone") -- used ONLY by the public, unauthenticated (token-signed,
        not API-key) preview-proxy route in routers/sandboxes.py
        (docs/NETWORK-INGRESS-DESIGN.md). That route has no account context
        to scope by: the caller of a shared preview link was never asked
        for an API key. Ownership there is enforced a different way instead
        -- the signed preview token itself is minted only by the
        API-key-authenticated, account-scoped `POST .../preview/{port}`
        route (which DOES use `get_for_account` above), and the token binds
        the exact session_id + port it was minted for, so a forged or
        reused-across-sessions token still fails signature/claim validation
        before this method is ever called. Do not use this method from any
        other route.
        """
        result = await self.db.execute(select(SandboxSession).where(SandboxSession.id == session_id))
        return result.scalar_one_or_none()

    async def list_for_account(self, *, account_id: str, active_only: bool = False) -> list[SandboxSession]:
        query = select(SandboxSession).where(SandboxSession.account_id == account_id)
        if active_only:
            query = query.where(SandboxSession.destroyed_at.is_(None))
        query = query.order_by(SandboxSession.created_at.desc())
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def count_active_for_account(self, account_id: str) -> int:
        result = await self.db.execute(
            select(func.count())
            .select_from(SandboxSession)
            .where(SandboxSession.account_id == account_id, SandboxSession.destroyed_at.is_(None))
        )
        return int(result.scalar_one())

    async def count_active_total(self) -> int:
        """Cluster-wide active count across ALL accounts -- backs the
        global concurrent-sandbox cap, independent of any one account's
        own (much smaller) per-account cap."""
        result = await self.db.execute(
            select(func.count()).select_from(SandboxSession).where(SandboxSession.destroyed_at.is_(None))
        )
        return int(result.scalar_one())

    async def count_active_by_account(self) -> dict[str, int]:
        """Active-session count grouped by account_id, across ALL accounts
        -- backs the admin cluster-metrics endpoint's per-account breakdown
        (docs/ADMIN-ROLE-DESIGN.md). Admin-route-only, same "one deliberate
        unscoped exception" posture as AccountRepository.list_all above."""
        result = await self.db.execute(
            select(SandboxSession.account_id, func.count())
            .where(SandboxSession.destroyed_at.is_(None))
            .group_by(SandboxSession.account_id)
        )
        return {account_id: count for account_id, count in result.all()}

    async def count_total_for_account(self, account_id: str) -> int:
        """Lifetime session count for this account -- active or destroyed,
        every sandbox ever created. Backs the "has this account ever made a
        sandbox" signal (dashboard Quick Start gating) and the admin
        per-account breakdown, distinct from count_active_for_account which
        only counts sessions still running right now."""
        result = await self.db.execute(
            select(func.count()).select_from(SandboxSession).where(SandboxSession.account_id == account_id)
        )
        return int(result.scalar_one())

    async def count_total_by_account(self) -> dict[str, int]:
        """Lifetime session count grouped by account_id, across ALL accounts
        -- backs the admin cluster-metrics endpoint's per-account breakdown
        (docs/ADMIN-ROLE-DESIGN.md). Admin-route-only, same "one deliberate
        unscoped exception" posture as AccountRepository.list_all above."""
        result = await self.db.execute(select(SandboxSession.account_id, func.count()).group_by(SandboxSession.account_id))
        return {account_id: count for account_id, count in result.all()}

    async def sessions_created_since_all(self, *, since: datetime) -> list[SandboxSession]:
        """Same as sessions_created_since, but across ALL accounts, no
        account_id scoping -- backs the admin cluster-metrics endpoint's
        cluster-wide monthly-hours total (docs/ADMIN-ROLE-DESIGN.md).
        Admin-route-only."""
        result = await self.db.execute(
            select(SandboxSession).where(SandboxSession.created_at >= since)
        )
        return list(result.scalars().all())

    async def mark_destroyed(
        self, *, session_id: str, duration_seconds: float, reason: str
    ) -> None:
        result = await self.db.execute(select(SandboxSession).where(SandboxSession.id == session_id))
        row = result.scalar_one_or_none()
        if row is None:
            return
        row.destroyed_at = _utcnow()
        row.duration_seconds = duration_seconds
        row.destroyed_reason = reason
        await self.db.commit()

    async def sessions_created_since(self, *, account_id: str, since: datetime) -> list[SandboxSession]:
        """All sessions (active or destroyed) for this account with any
        overlap with the window starting at `since` — used for monthly
        usage accounting (see usage_policy.py)."""
        result = await self.db.execute(
            select(SandboxSession).where(
                SandboxSession.account_id == account_id,
                SandboxSession.created_at >= since,
            )
        )
        return list(result.scalars().all())

    async def list_active_older_than(self, *, cutoff: datetime) -> list[SandboxSession]:
        """All still-active sessions across every account created before
        `cutoff` — used by the reaper to enforce BOXXKITE_MAX_SESSION_MINUTES."""
        result = await self.db.execute(
            select(SandboxSession).where(
                SandboxSession.destroyed_at.is_(None), SandboxSession.created_at <= cutoff
            )
        )
        return list(result.scalars().all())

    async def list_active_older_than_for_account(
        self, *, account_id: str, cutoff: datetime
    ) -> list[SandboxSession]:
        """Same as `list_active_older_than`, scoped to one account — used by
        the reaper to ALSO reap the demo-playground account's sessions on
        their own much shorter BOXXKITE_DEMO_LIFETIME_MINUTES cutoff,
        independent of the global BOXXKITE_MAX_SESSION_MINUTES cutoff every
        other account gets (see reaper.py). Without this, a demo session's
        bookkeeping row would sit "active" — still counting against
        BOXXKITE_DEMO_MAX_CONCURRENT — for up to BOXXKITE_MAX_SESSION_MINUTES
        even though its pod was already killed minutes earlier by its own
        K8s activeDeadlineSeconds."""
        result = await self.db.execute(
            select(SandboxSession).where(
                SandboxSession.destroyed_at.is_(None),
                SandboxSession.account_id == account_id,
                SandboxSession.created_at <= cutoff,
            )
        )
        return list(result.scalars().all())


class PreviewTokenRevocationRepository:
    """Denylist read/write for network-ingress preview-URL tokens
    (docs/NETWORK-INGRESS-DESIGN.md) -- see `RevokedPreviewToken`'s own
    docstring in models_orm.py for why revocation is a denylist rather than
    a delete, and how `expires_at` is derived.

    Deliberately not scoped by `account_id` the way every other repository
    in this module is: `is_revoked` is called from the public, unauthenticated
    proxy route (same trust-boundary shape as
    `SandboxSessionRepository.get_by_id_unscoped`), which has no account
    context to scope by. Ownership is enforced upstream instead -- the mint
    route only lets an account revoke a `jti` embedded in a token minted for
    a session it already owns (see `revoke_preview_url` in
    routers/sandboxes.py, which calls `_get_active_session_or_404` first,
    exactly like the mint route does).
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def revoke(self, *, jti: str, session_id: str, port: int, expires_at: datetime) -> None:
        """Add `jti` to the denylist, idempotently (revoking an
        already-revoked or unknown jti is a harmless no-op, not an error --
        this route never needs to distinguish "was this ever a real,
        still-live token" from "already revoked", since both cases have the
        exact same desired end state: `jti` is now denylisted).

        Opportunistically purges rows whose own `expires_at` has already
        passed on every call -- cheap, bounded, and avoids this table
        growing without needing a separate reaper job (see
        RevokedPreviewToken's docstring for why that's safe)."""
        await self.db.execute(delete(RevokedPreviewToken).where(RevokedPreviewToken.expires_at < _utcnow()))
        existing = await self.db.execute(
            select(RevokedPreviewToken).where(RevokedPreviewToken.jti == jti)
        )
        if existing.scalar_one_or_none() is not None:
            await self.db.commit()
            return
        self.db.add(
            RevokedPreviewToken(
                jti=jti, session_id=session_id, port=port, expires_at=expires_at
            )
        )
        await self.db.commit()

    async def is_revoked(self, jti: str | None) -> bool:
        """A token minted before this feature existed (or one whose
        `create_preview_token` call somehow omitted a jti) has nothing to
        look up -- treat `jti=None` as "cannot be revoked", not as a lookup
        error, so this check never accidentally rejects an otherwise-valid
        token over a missing optional field."""
        if not jti:
            return False
        result = await self.db.execute(
            select(RevokedPreviewToken.jti).where(RevokedPreviewToken.jti == jti)
        )
        return result.scalar_one_or_none() is not None


class SecretRepository:
    """Read/write access for org-scoped secrets (docs/SECRETS-DESIGN.md).
    Follows `SandboxSessionRepository`/`SnapshotRepository`'s pattern
    exactly: every lookup takes `account_id` and folds it into the WHERE
    clause, so a secret belonging to a different account is structurally
    unreachable, never merely filtered out after the fact."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        account_id: str,
        name: str,
        ciphertext: str,
        nonce: str,
        wrapped_data_key: str,
        encryption_key_id: str,
        allowed_hosts: list[str],
        trust_tier: str | None = None,
    ) -> Secret:
        row = Secret(
            account_id=account_id,
            name=name,
            ciphertext=ciphertext,
            nonce=nonce,
            wrapped_data_key=wrapped_data_key,
            encryption_key_id=encryption_key_id,
            allowed_hosts=allowed_hosts,
            trust_tier=trust_tier,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_by_name_for_account(self, *, account_id: str, name: str) -> Secret | None:
        result = await self.db.execute(
            select(Secret).where(Secret.account_id == account_id, Secret.name == name)
        )
        return result.scalar_one_or_none()

    async def get_for_account(self, *, secret_id: str, account_id: str) -> Secret | None:
        """Fetch a secret scoped to account_id. Returns None for a secret
        owned by a different account -- same structural cross-tenant
        guarantee as every other repository in this module."""
        result = await self.db.execute(
            select(Secret).where(Secret.id == secret_id, Secret.account_id == account_id)
        )
        return result.scalar_one_or_none()

    async def list_for_account(self, account_id: str) -> list[Secret]:
        result = await self.db.execute(
            select(Secret).where(Secret.account_id == account_id).order_by(Secret.created_at.desc())
        )
        return list(result.scalars().all())

    async def resolve_names_for_account(
        self, *, account_id: str, names: list[str]
    ) -> dict[str, Secret]:
        """Resolve a list of names to rows, scoped to this account only --
        used at sandbox-session-create time to turn `secret_names` into
        real rows. A name with no matching row for this account is simply
        absent from the returned dict; the caller (routers/sandboxes.py)
        turns that into a 404, never leaking whether the name exists for
        some OTHER account."""
        if not names:
            return {}
        result = await self.db.execute(
            select(Secret).where(Secret.account_id == account_id, Secret.name.in_(names))
        )
        rows = result.scalars().all()
        return {row.name: row for row in rows}

    async def count_for_account(self, account_id: str) -> int:
        result = await self.db.execute(
            select(func.count()).select_from(Secret).where(Secret.account_id == account_id)
        )
        return int(result.scalar_one())

    async def touch_last_used(self, secret_id: str) -> None:
        result = await self.db.execute(select(Secret).where(Secret.id == secret_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.last_used_at = _utcnow()
            await self.db.commit()

    async def delete(self, *, account_id: str, secret_id: str) -> bool:
        """Hard-delete, scoped to account_id -- an account can only delete
        its own secrets. Returns False (never distinguishable from "never
        existed") for a foreign or already-gone id."""
        result = await self.db.execute(
            select(Secret).where(Secret.id == secret_id, Secret.account_id == account_id)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return False
        await self.db.delete(row)
        await self.db.commit()
        return True


class McpConnectionRepository:
    """Read/write access for org-scoped outbound-MCP connection grants
    (GitHub issues #116/#117, docs/OUTBOUND-MCP-DESIGN.md §3). Follows
    `SecretRepository`'s pattern exactly: every lookup takes `account_id`
    and folds it into the WHERE clause, so a connection belonging to a
    different account is structurally unreachable, never merely filtered
    out after the fact."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        account_id: str,
        label: str,
        catalog_id: str,
        host: str,
    ) -> McpConnection:
        row = McpConnection(account_id=account_id, label=label, catalog_id=catalog_id, host=host)
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_by_label_for_account(self, *, account_id: str, label: str) -> McpConnection | None:
        result = await self.db.execute(
            select(McpConnection).where(
                McpConnection.account_id == account_id, McpConnection.label == label
            )
        )
        return result.scalar_one_or_none()

    async def list_for_account(self, account_id: str) -> list[McpConnection]:
        result = await self.db.execute(
            select(McpConnection)
            .where(McpConnection.account_id == account_id)
            .order_by(McpConnection.created_at)
        )
        return list(result.scalars().all())

    async def resolve_names_for_account(
        self, *, account_id: str, names: list[str]
    ) -> dict[str, McpConnection]:
        """Resolve a list of labels to rows, scoped to this account only --
        used at sandbox-session-create time to turn `mcp_connection_names`
        into real rows, the same shape `SecretRepository.
        resolve_names_for_account` already provides for `secret_names`. A
        label with no matching row for this account is simply absent from
        the returned dict; the caller (usage_policy.py) turns that into a
        404, never leaking whether the label exists for some OTHER
        account."""
        if not names:
            return {}
        result = await self.db.execute(
            select(McpConnection).where(
                McpConnection.account_id == account_id, McpConnection.label.in_(names)
            )
        )
        rows = result.scalars().all()
        return {row.label: row for row in rows}

    async def count_for_account(self, account_id: str) -> int:
        result = await self.db.execute(
            select(func.count()).select_from(McpConnection).where(McpConnection.account_id == account_id)
        )
        return int(result.scalar_one())

    async def delete(self, *, account_id: str, connection_id: str) -> bool:
        """Hard-delete, scoped to account_id -- an account can only delete
        its own connections. Returns False (never distinguishable from
        "never existed") for a foreign or already-gone id."""
        result = await self.db.execute(
            select(McpConnection).where(
                McpConnection.id == connection_id, McpConnection.account_id == account_id
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            return False
        await self.db.delete(row)
        await self.db.commit()
        return True


class ExecLogEntryRepository:
    """Read/write access for the exec/file-op audit log
    (`docs/SANDBOX-OBSERVABILITY-DESIGN.md` section 3). `create` is the
    write side, called from `_log_exec_entry`; `list_for_session`/
    `count_for_session`/`list_after` back `GET .../log` and `GET .../watch`
    in routers/sandboxes.py. `list_across_accounts`/`count_across_accounts`
    back the admin-gated `GET /v1/admin/audit-log` (docs/ADMIN-ROLE-DESIGN.md,
    closing GitHub issue #140) -- the only methods on this repository that
    are NOT scoped to a single, already-authorized session_id, mirroring
    how AccountRepository.list_all/count_total are the only unscoped reads
    on that repository."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_across_accounts(
        self, *, account_id: str | None, limit: int, offset: int
    ) -> list[ExecLogEntry]:
        """Page through exec_log_entries across every session, newest
        first -- optionally narrowed to one account via `account_id`. Only
        reachable via the admin-gated route; every other read on this
        repository is scoped to a session_id a caller already owns."""
        query = select(ExecLogEntry)
        if account_id is not None:
            query = query.where(ExecLogEntry.account_id == account_id)
        query = (
            query.order_by(ExecLogEntry.started_at.desc(), ExecLogEntry.id.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def count_across_accounts(self, *, account_id: str | None) -> int:
        query = select(func.count()).select_from(ExecLogEntry)
        if account_id is not None:
            query = query.where(ExecLogEntry.account_id == account_id)
        result = await self.db.execute(query)
        return int(result.scalar_one())

    async def list_for_session(
        self, *, session_id: str, limit: int, offset: int
    ) -> list[ExecLogEntry]:
        """Page through a session's log, oldest first (so pagination is
        stable and matches the order operations actually happened in) --
        scoping to `session_id` alone is safe here because callers always
        resolve `session_id` -> row via `_get_active_session_or_404` (which
        is itself account-scoped) before calling this."""
        result = await self.db.execute(
            select(ExecLogEntry)
            .where(ExecLogEntry.session_id == session_id)
            .order_by(ExecLogEntry.started_at, ExecLogEntry.id)
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def count_for_session(self, *, session_id: str) -> int:
        result = await self.db.execute(
            select(func.count()).select_from(ExecLogEntry).where(ExecLogEntry.session_id == session_id)
        )
        return int(result.scalar_one())

    async def get_for_account(self, *, entry_id: str, account_id: str) -> ExecLogEntry | None:
        """Fetch a single row by id, scoped to `account_id` at the database
        layer -- the structural cross-tenant guarantee this module's
        docstring promises, applied here for `GET .../takeover-recordings/
        {entry_id}` (GitHub issue #133 replay route). A foreign or
        nonexistent `entry_id` both return None; the caller still must
        separately confirm `entry.session_id` matches the URL's session_id
        and that it's actually a `takeover_end` row with a recording
        pointer -- this method only proves account ownership."""
        result = await self.db.execute(
            select(ExecLogEntry).where(ExecLogEntry.id == entry_id, ExecLogEntry.account_id == account_id)
        )
        return result.scalar_one_or_none()

    async def list_after(
        self, *, session_id: str, after_id: str | None, limit: int
    ) -> list[ExecLogEntry]:
        """Rows newer than `after_id` (exclusive), oldest first -- backs the
        `/watch` SSE polling loop. `after_id` is `None` on a stream's first
        poll, returning the most recent `limit` rows as the initial batch so
        a newly-connected watcher doesn't have to wait for the *next* write
        to see anything."""
        base_query = select(ExecLogEntry).where(ExecLogEntry.session_id == session_id)
        if after_id is None:
            query = base_query.order_by(ExecLogEntry.started_at.desc(), ExecLogEntry.id.desc()).limit(limit)
            result = await self.db.execute(query)
            return list(reversed(result.scalars().all()))

        after_row = await self.db.execute(select(ExecLogEntry).where(ExecLogEntry.id == after_id))
        after = after_row.scalar_one_or_none()
        if after is None:
            # The cursor row is gone (shouldn't happen in practice -- rows are
            # never deleted except via session cascade-delete) -- fall back to
            # "no new rows" rather than re-sending the whole history.
            return []
        query = (
            base_query.where(
                (ExecLogEntry.started_at > after.started_at)
                | ((ExecLogEntry.started_at == after.started_at) & (ExecLogEntry.id > after.id))
            )
            .order_by(ExecLogEntry.started_at, ExecLogEntry.id)
            .limit(limit)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def _last_chained_row_hash(self, session_id: str) -> str:
        """The most recent *chained* row's hash for this session, or the
        genesis constant if none exists yet (either no prior rows, or only
        pre-hash-chaining legacy rows with row_hash IS NULL) --
        docs/TAMPER-EVIDENT-AUDIT-DESIGN.md §4/§6. Covered by the existing
        `ix_exec_log_entries_session_started` index."""
        result = await self.db.execute(
            select(ExecLogEntry.row_hash)
            .where(ExecLogEntry.session_id == session_id, ExecLogEntry.row_hash.isnot(None))
            .order_by(ExecLogEntry.started_at.desc(), ExecLogEntry.id.desc())
            .limit(1)
        )
        row_hash = result.scalar_one_or_none()
        return row_hash if row_hash is not None else GENESIS_HASH

    async def create(
        self,
        *,
        session_id: str,
        account_id: str,
        source: str,
        operation: str,
        detail: dict,
        exit_code: int | None,
        output_truncated: str | None,
        started_at: datetime,
        duration_ms: int,
    ) -> ExecLogEntry:
        # Hash-chained tamper-evidence (GitHub issue #136,
        # docs/TAMPER-EVIDENT-AUDIT-DESIGN.md §6): row_hash/prev_hash are
        # computed here and inserted in the same INSERT as the row itself
        # (never a follow-up UPDATE). Reading the session's most recent
        # chained row and inserting the new one is a read-then-write
        # sequence, not atomic on its own -- two genuinely concurrent writers
        # to the same session (e.g. an agent's /exec racing a human-takeover
        # periodic snapshot writer) could otherwise both read the same
        # prev_hash and each compute a row chaining from it, forking the
        # chain. get_exec_log_chain_lock serializes this per session_id so
        # that can't happen (see audit_chain_lock.py's own docstring for the
        # single-process-only caveat this carries).
        async with get_exec_log_chain_lock(session_id):
            row_id = _new_uuid()
            prev_hash = await self._last_chained_row_hash(session_id)
            canonical_fields = {
                "id": row_id,
                "session_id": session_id,
                "account_id": account_id,
                "source": source,
                "operation": operation,
                "detail": detail,
                "exit_code": exit_code,
                "output_truncated": output_truncated,
                "started_at": canonical_started_at(started_at),
                "duration_ms": duration_ms,
            }
            row_hash = compute_row_hash(prev_hash, canonical_fields)

            row = ExecLogEntry(
                id=row_id,
                session_id=session_id,
                account_id=account_id,
                source=source,
                operation=operation,
                detail=detail,
                exit_code=exit_code,
                output_truncated=output_truncated,
                started_at=started_at,
                duration_ms=duration_ms,
                row_hash=row_hash,
                prev_hash=prev_hash,
            )
            self.db.add(row)
            await self.db.commit()
            await self.db.refresh(row)
            return row

    # Grouping column for each `group_by` value GET /v1/usage/rollup accepts
    # (GitHub issue #162). `func.date(...)` truncates a timestamp to its
    # UTC calendar day and is supported the same way by both this project's
    # dev/test SQLite and production Postgres, so "day" grouping needs no
    # dialect-specific branch.
    _ROLLUP_GROUP_COLUMNS: dict[str, Any] = {
        "session": ExecLogEntry.session_id,
        "operation": ExecLogEntry.operation,
        "day": func.date(ExecLogEntry.started_at),
    }

    async def rollup_for_account(
        self,
        *,
        account_id: str,
        group_by: Literal["session", "day", "operation"],
        start: datetime | None,
        end: datetime | None,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[str, int, int]], int, int, int]:
        """Duration/operation-count attribution over this account's own
        exec-log rows (GitHub issue #162's read-only rollup) -- account-scoped
        the same way every other read on this repository is, since the only
        caller (`routers/usage.py`) never accepts an `account_id` from the
        request itself.

        Returns `(groups, total_duration_ms, total_operation_count,
        group_count)`: `groups` is a page of `(group_key, duration_ms,
        operation_count)` tuples ordered by `duration_ms` descending;
        `total_duration_ms`/`total_operation_count` cover every matching row
        regardless of the page window; `group_count` is the number of
        distinct groups matching the filter, for pagination.
        """
        group_column = self._ROLLUP_GROUP_COLUMNS[group_by]
        filters = [ExecLogEntry.account_id == account_id]
        if start is not None:
            filters.append(ExecLogEntry.started_at >= start)
        if end is not None:
            filters.append(ExecLogEntry.started_at < end)

        totals_result = await self.db.execute(
            select(
                func.coalesce(func.sum(ExecLogEntry.duration_ms), 0),
                func.count(ExecLogEntry.id),
            ).where(*filters)
        )
        total_duration_ms, total_operation_count = totals_result.one()

        group_count_result = await self.db.execute(
            select(func.count(func.distinct(group_column))).where(*filters)
        )
        group_count = int(group_count_result.scalar_one())

        groups_result = await self.db.execute(
            select(
                group_column.label("group_key"),
                func.coalesce(func.sum(ExecLogEntry.duration_ms), 0).label("duration_ms"),
                func.count(ExecLogEntry.id).label("operation_count"),
            )
            .where(*filters)
            .group_by(group_column)
            .order_by(func.sum(ExecLogEntry.duration_ms).desc())
            .limit(limit)
            .offset(offset)
        )
        groups = [
            (str(row.group_key), int(row.duration_ms), int(row.operation_count))
            for row in groups_result.all()
        ]
        return groups, int(total_duration_ms), int(total_operation_count), group_count


class SnapshotRepository:
    """Read/write access for filesystem snapshots (docs/SNAPSHOT-DESIGN.md).
    Follows `SandboxSessionRepository`'s pattern exactly: every lookup takes
    `account_id` and folds it into the WHERE clause, so a snapshot belonging
    to a different account is structurally unreachable, not just filtered
    out after the fact."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        snapshot_id: str,
        account_id: str,
        session_id: str | None,
        label: str | None,
        storage_key_prefix: str,
        status: str = "pending",
        size: str | None = None,
        storage_gb: float | None = None,
        image_id: str | None = None,
        secret_names: list[str] | None = None,
        volume_mounts: dict[str, str] | None = None,
        mcp_connection_names: list[str] | None = None,
        gpu_count: int | None = None,
    ) -> Snapshot:
        row = Snapshot(
            id=snapshot_id,
            account_id=account_id,
            session_id=session_id,
            label=label,
            storage_key_prefix=storage_key_prefix,
            status=status,
            size=size,
            storage_gb=storage_gb,
            image_id=image_id,
            secret_names=secret_names,
            volume_mounts=volume_mounts,
            mcp_connection_names=mcp_connection_names,
            gpu_count=gpu_count,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def mark_completed(self, *, snapshot_id: str, size_bytes: int) -> None:
        result = await self.db.execute(select(Snapshot).where(Snapshot.id == snapshot_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.status = "completed"
            row.size_bytes = size_bytes
            await self.db.commit()

    async def mark_failed(self, *, snapshot_id: str) -> None:
        result = await self.db.execute(select(Snapshot).where(Snapshot.id == snapshot_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.status = "failed"
            await self.db.commit()

    async def delete_row(self, snapshot_id: str) -> None:
        """Hard-delete a bookkeeping row (used to roll back a failed create,
        same pattern as SandboxSessionRepository.delete_row)."""
        result = await self.db.execute(select(Snapshot).where(Snapshot.id == snapshot_id))
        row = result.scalar_one_or_none()
        if row is not None:
            await self.db.delete(row)
            await self.db.commit()

    async def get_for_account(self, *, snapshot_id: str, account_id: str) -> Snapshot | None:
        """Fetch a snapshot scoped to account_id. Returns None for a
        snapshot owned by a different account -- see this module's
        docstring for why the caller cannot distinguish "doesn't exist"
        from "belongs to someone else"."""
        result = await self.db.execute(
            select(Snapshot).where(Snapshot.id == snapshot_id, Snapshot.account_id == account_id)
        )
        return result.scalar_one_or_none()

    async def list_for_session(self, *, session_id: str, account_id: str) -> list[Snapshot]:
        result = await self.db.execute(
            select(Snapshot)
            .where(
                Snapshot.session_id == session_id,
                Snapshot.account_id == account_id,
                Snapshot.deleted_at.is_(None),
            )
            .order_by(Snapshot.created_at.desc())
        )
        return list(result.scalars().all())

    async def count_active_for_account(self, account_id: str) -> int:
        """Non-deleted snapshot count -- backs BOXXKITE_MAX_SNAPSHOTS_PER_ACCOUNT."""
        result = await self.db.execute(
            select(func.count())
            .select_from(Snapshot)
            .where(Snapshot.account_id == account_id, Snapshot.deleted_at.is_(None))
        )
        return int(result.scalar_one())

    async def mark_deleted(self, *, snapshot_id: str) -> None:
        result = await self.db.execute(select(Snapshot).where(Snapshot.id == snapshot_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.deleted_at = _utcnow()
            await self.db.commit()


class SandboxImageRepository:
    """Read/write access for declarative-builder custom images
    (docs/DECLARATIVE-BUILDER-DESIGN.md). Follows `SnapshotRepository`'s
    pattern exactly: every lookup takes `account_id` and folds it into the
    WHERE clause, so an image belonging to a different account is
    structurally unreachable, not just filtered out after the fact."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        image_id: str,
        account_id: str,
        label: str | None,
        base: str,
        python_packages: list[str],
        apt_packages: list[str],
        cache_key: str,
        status: str = "queued",
        npm_packages: list[str] | None = None,
    ) -> SandboxImage:
        row = SandboxImage(
            id=image_id,
            account_id=account_id,
            label=label,
            base=base,
            python_packages=python_packages,
            apt_packages=apt_packages,
            npm_packages=npm_packages or [],
            cache_key=cache_key,
            status=status,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_for_account(self, *, image_id: str, account_id: str) -> SandboxImage | None:
        """Fetch an image scoped to account_id. Returns None for an image
        owned by a different account -- see this module's docstring for why
        the caller cannot distinguish "doesn't exist" from "belongs to
        someone else"."""
        result = await self.db.execute(
            select(SandboxImage).where(SandboxImage.id == image_id, SandboxImage.account_id == account_id)
        )
        return result.scalar_one_or_none()

    async def list_for_account(self, *, account_id: str) -> list[SandboxImage]:
        result = await self.db.execute(
            select(SandboxImage)
            .where(SandboxImage.account_id == account_id, SandboxImage.deleted_at.is_(None))
            .order_by(SandboxImage.created_at.desc())
        )
        return list(result.scalars().all())

    async def count_active_for_account(self, account_id: str) -> int:
        """Non-deleted image count -- backs BOXXKITE_MAX_IMAGES_PER_ACCOUNT."""
        result = await self.db.execute(
            select(func.count())
            .select_from(SandboxImage)
            .where(SandboxImage.account_id == account_id, SandboxImage.deleted_at.is_(None))
        )
        return int(result.scalar_one())

    async def count_in_flight_total(self) -> int:
        """Cluster-wide count of builds not yet resolved to a terminal
        status ("queued", "building", or "scanning"), across ALL accounts
        combined -- backs BOXXKITE_GLOBAL_MAX_CONCURRENT_IMAGE_BUILDS.
        Deliberately NOT the same query as count_active_for_account (which
        also counts completed/failed/rejected non-deleted rows, the right
        definition for the per-account image-count cap, but the wrong one
        for a build-concurrency cap)."""
        result = await self.db.execute(
            select(func.count())
            .select_from(SandboxImage)
            .where(SandboxImage.status.in_(["queued", "building", "scanning"]))
        )
        return int(result.scalar_one())

    async def find_cached_completed(
        self, *, account_id: str, cache_key: str, not_before: datetime
    ) -> SandboxImage | None:
        """Most recent `completed` image for this account with a matching
        cache_key, created at or after `not_before` -- backs the 24h build
        cache (docs/DECLARATIVE-BUILDER-DESIGN.md's cache requirement).
        Deliberately scoped to `account_id` -- a cache hit never reuses
        another account's build, even for an identical package spec."""
        result = await self.db.execute(
            select(SandboxImage)
            .where(
                SandboxImage.account_id == account_id,
                SandboxImage.cache_key == cache_key,
                SandboxImage.status == "completed",
                SandboxImage.deleted_at.is_(None),
                SandboxImage.created_at >= not_before,
            )
            .order_by(SandboxImage.created_at.desc())
        )
        return result.scalars().first()

    async def mark_building(self, *, image_id: str) -> None:
        await self._set_status(image_id, status="building")

    async def mark_scanning(self, *, image_id: str) -> None:
        await self._set_status(image_id, status="scanning")

    async def mark_completed(
        self, *, image_id: str, digest: str, registry_ref: str, scan_result: dict
    ) -> None:
        result = await self.db.execute(select(SandboxImage).where(SandboxImage.id == image_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.status = "completed"
            row.digest = digest
            row.registry_ref = registry_ref
            row.scan_result = scan_result
            row.completed_at = _utcnow()
            await self.db.commit()

    async def mark_failed(self, *, image_id: str, failure_reason: str) -> None:
        await self._set_status(image_id, status="failed", failure_reason=failure_reason)

    async def mark_rejected(self, *, image_id: str, failure_reason: str, scan_result: dict | None = None) -> None:
        result = await self.db.execute(select(SandboxImage).where(SandboxImage.id == image_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.status = "rejected"
            row.failure_reason = failure_reason
            if scan_result is not None:
                row.scan_result = scan_result
            await self.db.commit()

    async def _set_status(self, image_id: str, *, status: str, failure_reason: str | None = None) -> None:
        result = await self.db.execute(select(SandboxImage).where(SandboxImage.id == image_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.status = status
            if failure_reason is not None:
                row.failure_reason = failure_reason
            await self.db.commit()

    async def mark_deleted(self, *, image_id: str) -> None:
        result = await self.db.execute(select(SandboxImage).where(SandboxImage.id == image_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.deleted_at = _utcnow()
            await self.db.commit()


class SandboxVolumeRepository:
    """Read/write access for independent PVC-backed volumes
    (docs/EXTERNAL-STORAGE-MOUNTING-DESIGN.md's Volume addendum). Follows
    SandboxImageRepository's exact pattern: every lookup takes account_id
    and folds it into the WHERE clause."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        volume_id: str,
        account_id: str,
        label: str | None,
        size_gb: float,
        status: str = "queued",
    ) -> SandboxVolume:
        row = SandboxVolume(id=volume_id, account_id=account_id, label=label, size_gb=size_gb, status=status)
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_for_account(self, *, volume_id: str, account_id: str) -> SandboxVolume | None:
        result = await self.db.execute(
            select(SandboxVolume).where(SandboxVolume.id == volume_id, SandboxVolume.account_id == account_id)
        )
        return result.scalar_one_or_none()

    async def list_for_account(self, *, account_id: str) -> list[SandboxVolume]:
        result = await self.db.execute(
            select(SandboxVolume)
            .where(SandboxVolume.account_id == account_id, SandboxVolume.deleted_at.is_(None))
            .order_by(SandboxVolume.created_at.desc())
        )
        return list(result.scalars().all())

    async def count_active_for_account(self, account_id: str) -> int:
        result = await self.db.execute(
            select(func.count())
            .select_from(SandboxVolume)
            .where(SandboxVolume.account_id == account_id, SandboxVolume.deleted_at.is_(None))
        )
        return int(result.scalar_one())

    async def mark_creating(self, *, volume_id: str) -> None:
        await self._set_status(volume_id, status="creating")

    async def mark_ready(self, *, volume_id: str, pvc_name: str) -> None:
        result = await self.db.execute(select(SandboxVolume).where(SandboxVolume.id == volume_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.status = "ready"
            row.pvc_name = pvc_name
            await self.db.commit()

    async def mark_failed(self, *, volume_id: str, failure_reason: str) -> None:
        await self._set_status(volume_id, status="failed", failure_reason=failure_reason)

    async def _set_status(self, volume_id: str, *, status: str, failure_reason: str | None = None) -> None:
        result = await self.db.execute(select(SandboxVolume).where(SandboxVolume.id == volume_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.status = status
            if failure_reason is not None:
                row.failure_reason = failure_reason
            await self.db.commit()

    async def mark_deleted(self, *, volume_id: str) -> None:
        result = await self.db.execute(select(SandboxVolume).where(SandboxVolume.id == volume_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.deleted_at = _utcnow()
            await self.db.commit()


class RefreshTokenRepository:
    """Read/write access for opt-in dashboard refresh tokens (issue #79).
    Lookup is by hash alone (like `ApiKeyRepository.get_active_by_hash`) --
    the hash itself is the full credential, so there is no account_id to
    additionally scope by until after it resolves."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, *, account_id: str, token_hash: str, expires_at: datetime) -> RefreshToken:
        row = RefreshToken(account_id=account_id, token_hash=token_hash, expires_at=expires_at)
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        """Returns the row regardless of revoked/expired state -- callers
        (routers/auth.py's refresh handler) need to distinguish "never
        existed", "expired", and "already revoked" (a replay signal) from
        each other, so filtering here would destroy that distinction."""
        result = await self.db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
        return result.scalar_one_or_none()

    async def revoke(self, *, token_id: str) -> None:
        result = await self.db.execute(select(RefreshToken).where(RefreshToken.id == token_id))
        row = result.scalar_one_or_none()
        if row is not None and row.revoked_at is None:
            row.revoked_at = _utcnow()
            await self.db.commit()

    async def revoke_all_for_account(self, account_id: str) -> None:
        """Revoke every not-yet-revoked refresh token for an account --
        called on detected token reuse (suspected theft) and on a
        successful password reset (kill any session a previous holder of
        the password may still have)."""
        result = await self.db.execute(
            select(RefreshToken).where(RefreshToken.account_id == account_id, RefreshToken.revoked_at.is_(None))
        )
        now = _utcnow()
        for row in result.scalars().all():
            row.revoked_at = now
        await self.db.commit()


class PasswordResetTokenRepository:
    """Read/write access for opt-in password-reset tokens (issue #79)."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, *, account_id: str, token_hash: str, expires_at: datetime) -> PasswordResetToken:
        row = PasswordResetToken(account_id=account_id, token_hash=token_hash, expires_at=expires_at)
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_active_by_hash(self, token_hash: str) -> PasswordResetToken | None:
        """Not-yet-used, not-yet-expired only -- POST .../confirm treats
        anything else (unknown hash, already used, expired) identically as
        an "invalid or expired token" 400, never distinguishing which."""
        result = await self.db.execute(
            select(PasswordResetToken).where(
                PasswordResetToken.token_hash == token_hash,
                PasswordResetToken.used_at.is_(None),
                PasswordResetToken.expires_at > _utcnow(),
            )
        )
        return result.scalar_one_or_none()

    async def mark_used(self, *, token_id: str) -> None:
        result = await self.db.execute(select(PasswordResetToken).where(PasswordResetToken.id == token_id))
        row = result.scalar_one_or_none()
        if row is not None:
            row.used_at = _utcnow()
            await self.db.commit()

    async def invalidate_active_for_account(self, account_id: str) -> None:
        """Stamp every other still-active reset token for this account as
        used, so at most one outstanding reset link/token is ever valid at
        once -- called both when a new reset is requested and after a
        successful confirm."""
        result = await self.db.execute(
            select(PasswordResetToken).where(
                PasswordResetToken.account_id == account_id,
                PasswordResetToken.used_at.is_(None),
            )
        )
        now = _utcnow()
        for row in result.scalars().all():
            row.used_at = now
        await self.db.commit()


class EmailVerificationTokenRepository:
    """Read/write access for opt-in email-verification tokens (issue #79).
    Follows `PasswordResetTokenRepository`'s exact pattern."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, *, account_id: str, token_hash: str, expires_at: datetime) -> EmailVerificationToken:
        row = EmailVerificationToken(account_id=account_id, token_hash=token_hash, expires_at=expires_at)
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_active_by_hash(self, token_hash: str) -> EmailVerificationToken | None:
        result = await self.db.execute(
            select(EmailVerificationToken).where(
                EmailVerificationToken.token_hash == token_hash,
                EmailVerificationToken.used_at.is_(None),
                EmailVerificationToken.expires_at > _utcnow(),
            )
        )
        return result.scalar_one_or_none()

    async def mark_used(self, *, token_id: str) -> None:
        result = await self.db.execute(
            select(EmailVerificationToken).where(EmailVerificationToken.id == token_id)
        )
        row = result.scalar_one_or_none()
        if row is not None:
            row.used_at = _utcnow()
            await self.db.commit()

    async def invalidate_active_for_account(self, account_id: str) -> None:
        result = await self.db.execute(
            select(EmailVerificationToken).where(
                EmailVerificationToken.account_id == account_id,
                EmailVerificationToken.used_at.is_(None),
            )
        )
        now = _utcnow()
        for row in result.scalars().all():
            row.used_at = now
        await self.db.commit()


class AdminAccessLogRepository:
    """Write side of `AdminAccessLog` -- see that model's docstring. No
    read/query methods exist here yet (nothing in this codebase surfaces
    this log back through an API); add one only alongside a concrete need,
    same YAGNI posture the rest of this module holds."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def record(self, *, admin_account_id: str, endpoint: str) -> None:
        row = AdminAccessLog(admin_account_id=admin_account_id, endpoint=endpoint)
        self.db.add(row)
        await self.db.commit()


class OAuthClientRepository:
    """Read/write access for `OAuthClient` -- MCP clients that have
    dynamically self-registered via `POST /oauth/register`
    (docs/MCP-OAUTH-AND-SOCIAL-LOGIN-DESIGN.md §3)."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, *, client_id: str, client_name: str, redirect_uris: list[str]) -> OAuthClient:
        row = OAuthClient(client_id=client_id, client_name=client_name, redirect_uris=redirect_uris)
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_by_client_id(self, client_id: str) -> OAuthClient | None:
        result = await self.db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
        return result.scalar_one_or_none()


class OAuthAuthorizationCodeRepository:
    """Read/write access for `OAuthAuthorizationCode` -- one row per
    in-flight `GET /oauth/authorize` grant. See that model's docstring for
    the single-use/short-TTL contract this repository enforces."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        code: str,
        client_id: str,
        account_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str | None,
        expires_at: datetime,
    ) -> OAuthAuthorizationCode:
        row = OAuthAuthorizationCode(
            code=code,
            client_id=client_id,
            account_id=account_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            expires_at=expires_at,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_valid_by_code(self, code: str) -> OAuthAuthorizationCode | None:
        """Fetch the code only if it is still unconsumed and unexpired --
        the two conditions `POST /oauth/token` must check before exchanging
        it. A caller that finds nothing here should return a generic
        `invalid_grant` (RFC 6749 §5.2), never distinguish "doesn't exist"
        from "expired" from "already consumed"."""
        result = await self.db.execute(
            select(OAuthAuthorizationCode).where(
                OAuthAuthorizationCode.code == code,
                OAuthAuthorizationCode.consumed_at.is_(None),
                OAuthAuthorizationCode.expires_at > _utcnow(),
            )
        )
        return result.scalar_one_or_none()

    async def mark_consumed(self, *, code_id: str) -> bool:
        """Atomically mark the code consumed, returning True only if this
        call is the one that actually flipped it.

        Must be a single conditional `UPDATE ... WHERE consumed_at IS NULL`,
        not a SELECT-then-write -- two concurrent exchanges of the same code
        (a leaked code, or a client retrying after a timeout) would otherwise
        both read `consumed_at IS NULL` before either commits, and both go
        on to mint a token pair from what's supposed to be a single-use
        code. The caller must only issue tokens when this returns True."""
        result = await self.db.execute(
            update(OAuthAuthorizationCode)
            .where(
                OAuthAuthorizationCode.id == code_id,
                OAuthAuthorizationCode.consumed_at.is_(None),
            )
            .values(consumed_at=_utcnow())
        )
        await self.db.commit()
        return result.rowcount == 1


class OAuthTokenRepository:
    """Read/write access for `OAuthToken` -- issued refresh tokens. See that
    model's docstring for the rotation/reuse-detection contract."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self, *, client_id: str, account_id: str, refresh_token_hash: str, rotated_from: str | None = None
    ) -> OAuthToken:
        row = OAuthToken(
            client_id=client_id,
            account_id=account_id,
            refresh_token_hash=refresh_token_hash,
            rotated_from=rotated_from,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_by_hash(self, refresh_token_hash: str) -> OAuthToken | None:
        """Fetch by hash regardless of revoked status -- reuse detection
        needs to see an already-revoked row too, to distinguish "never
        issued"/unknown token (RFC 6749 §5.2 invalid_grant, nothing more to
        do) from "this exact token was already rotated away" (theft signal,
        revoke the whole family -- see `revoke_family`)."""
        result = await self.db.execute(
            select(OAuthToken).where(OAuthToken.refresh_token_hash == refresh_token_hash)
        )
        return result.scalar_one_or_none()

    async def revoke(self, *, token_id: str) -> bool:
        """Atomically revoke, returning True only if this call is the one
        that actually flipped `revoked_at`.

        Must be a single conditional `UPDATE ... WHERE revoked_at IS NULL`,
        not a SELECT-then-write -- two concurrent refresh_token grants
        presenting the same not-yet-rotated token (the actual theft
        scenario reuse detection exists to catch) would otherwise both read
        `revoked_at IS NULL` before either commits, and both mint an
        independent valid token pair from a single refresh token. The
        caller must only issue a new token pair when this returns True; a
        False return means another request rotated this token first and
        the caller should treat it as reuse (see `revoke_family`)."""
        result = await self.db.execute(
            update(OAuthToken)
            .where(OAuthToken.id == token_id, OAuthToken.revoked_at.is_(None))
            .values(revoked_at=_utcnow())
        )
        await self.db.commit()
        return result.rowcount == 1

    async def revoke_family(self, *, token_id: str) -> None:
        """Revoke this token AND every descendant produced by rotating it
        forward (walking `rotated_from` in reverse) -- used on refresh-token
        reuse detection, where an attacker or the legitimate caller may have
        already rotated the presented (stale) token forward at least once
        more. Killing only the presented row would leave that later
        descendant token still valid, defeating the point of reuse
        detection (OAuth 2.1's recommended response to detected refresh
        token replay)."""
        pending = [token_id]
        while pending:
            current_id = pending.pop()
            await self.db.execute(
                update(OAuthToken)
                .where(OAuthToken.id == current_id, OAuthToken.revoked_at.is_(None))
                .values(revoked_at=_utcnow())
            )
            children = await self.db.execute(
                select(OAuthToken.id).where(OAuthToken.rotated_from == current_id)
            )
            pending.extend(row[0] for row in children.all())
        await self.db.commit()


class WebhookSubscriptionRepository:
    """Read/write access for webhook registrations (docs/WEBHOOKS-DESIGN.md).
    Follows `SandboxImageRepository`'s exact pattern: every lookup takes
    `account_id` and folds it into the WHERE clause, so a subscription
    belonging to a different account is structurally unreachable, not just
    filtered out after the fact."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        account_id: str,
        url: str,
        description: str | None,
        event_types: list[str],
        ciphertext: str,
        nonce: str,
        wrapped_data_key: str,
        encryption_key_id: str,
        payload_format: str = "boxxkite_v1",
        hec_token_ciphertext: str | None = None,
        hec_token_nonce: str | None = None,
        hec_token_wrapped_data_key: str | None = None,
        hec_token_encryption_key_id: str | None = None,
    ) -> WebhookSubscription:
        row = WebhookSubscription(
            account_id=account_id,
            url=url,
            description=description,
            event_types=event_types,
            ciphertext=ciphertext,
            nonce=nonce,
            wrapped_data_key=wrapped_data_key,
            encryption_key_id=encryption_key_id,
            payload_format=payload_format,
            hec_token_ciphertext=hec_token_ciphertext,
            hec_token_nonce=hec_token_nonce,
            hec_token_wrapped_data_key=hec_token_wrapped_data_key,
            hec_token_encryption_key_id=hec_token_encryption_key_id,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_for_account(
        self, *, subscription_id: str, account_id: str
    ) -> WebhookSubscription | None:
        """Fetch a subscription scoped to account_id. Returns None for a
        subscription owned by a different account -- same structural
        cross-tenant guarantee as every other repository in this module."""
        result = await self.db.execute(
            select(WebhookSubscription).where(
                WebhookSubscription.id == subscription_id, WebhookSubscription.account_id == account_id
            )
        )
        return result.scalar_one_or_none()

    async def list_for_account(self, account_id: str) -> list[WebhookSubscription]:
        result = await self.db.execute(
            select(WebhookSubscription)
            .where(WebhookSubscription.account_id == account_id)
            .order_by(WebhookSubscription.created_at.desc())
        )
        return list(result.scalars().all())

    async def list_active_for_account_and_event(
        self, *, account_id: str, event_type: str
    ) -> list[WebhookSubscription]:
        """Active subscriptions for this account whose `event_types` list
        contains `event_type` -- used at event-fire time
        (`webhooks.enqueue_event`). Per-account opt-in by construction: an
        account with zero subscriptions (the default for every account)
        gets an empty list back and nothing is ever enqueued for it, so
        this feature has no meaningful per-account or global cost until an
        account explicitly registers a webhook."""
        result = await self.db.execute(
            select(WebhookSubscription).where(
                WebhookSubscription.account_id == account_id,
                WebhookSubscription.is_active.is_(True),
            )
        )
        rows = result.scalars().all()
        return [row for row in rows if event_type in row.event_types]

    async def count_for_account(self, account_id: str) -> int:
        result = await self.db.execute(
            select(func.count()).select_from(WebhookSubscription).where(WebhookSubscription.account_id == account_id)
        )
        return int(result.scalar_one())

    async def touch_last_triggered(self, subscription_id: str) -> None:
        result = await self.db.execute(
            select(WebhookSubscription).where(WebhookSubscription.id == subscription_id)
        )
        row = result.scalar_one_or_none()
        if row is not None:
            row.last_triggered_at = _utcnow()
            await self.db.commit()

    async def delete(self, *, account_id: str, subscription_id: str) -> bool:
        """Hard-delete, scoped to account_id -- an account can only delete
        its own subscriptions. Returns False (never distinguishable from
        "never existed") for a foreign or already-gone id."""
        result = await self.db.execute(
            select(WebhookSubscription).where(
                WebhookSubscription.id == subscription_id, WebhookSubscription.account_id == account_id
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            return False
        await self.db.delete(row)
        await self.db.commit()
        return True


class WebhookDeliveryRepository:
    """Read/write access for webhook delivery attempts
    (docs/WEBHOOKS-DESIGN.md). Unlike every other repository in this module,
    `list_due` is deliberately UNSCOPED by account -- it backs the
    background delivery worker (`webhook_delivery.py`), which processes
    every account's due deliveries in one polling loop, the same
    "one deliberate, worker-only exception" posture
    `SandboxSessionRepository.list_active_older_than` already documents for
    the reaper."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        subscription_id: str,
        account_id: str,
        event_type: str,
        payload: dict,
    ) -> WebhookDelivery:
        row = WebhookDelivery(
            subscription_id=subscription_id,
            account_id=account_id,
            event_type=event_type,
            payload=payload,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def list_due(self, *, now: datetime, limit: int) -> list[WebhookDelivery]:
        """Pending deliveries whose next_attempt_at has arrived, across ALL
        accounts/subscriptions -- see this class's docstring for why this
        one method is deliberately unscoped."""
        result = await self.db.execute(
            select(WebhookDelivery)
            .where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now)
            .order_by(WebhookDelivery.next_attempt_at)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def list_for_subscription(
        self, *, subscription_id: str, account_id: str, limit: int, offset: int
    ) -> list[WebhookDelivery]:
        """Scoped by account_id even though subscription_id alone would
        already narrow the rows to one subscription -- defense in depth,
        same reasoning `ExecLogEntryRepository.list_for_session` documents:
        callers resolve subscription_id -> ownership via
        `WebhookSubscriptionRepository.get_for_account` first, but scoping
        here too means a future caller that forgets that check still can't
        leak another account's delivery rows."""
        result = await self.db.execute(
            select(WebhookDelivery)
            .where(WebhookDelivery.subscription_id == subscription_id, WebhookDelivery.account_id == account_id)
            .order_by(WebhookDelivery.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def mark_delivered(self, *, delivery_id: str, response_status_code: int, response_body: str) -> None:
        result = await self.db.execute(select(WebhookDelivery).where(WebhookDelivery.id == delivery_id))
        row = result.scalar_one_or_none()
        if row is None:
            return
        row.status = "delivered"
        row.attempt_count += 1
        row.last_attempt_at = _utcnow()
        row.delivered_at = _utcnow()
        row.response_status_code = response_status_code
        row.response_body_truncated = response_body
        await self.db.commit()

    async def record_failed_attempt(
        self,
        *,
        delivery_id: str,
        next_attempt_at: datetime | None,
        response_status_code: int | None,
        response_body: str | None,
        failure_reason: str,
        exhausted: bool,
    ) -> None:
        """Records one failed attempt. If `exhausted` is True (attempt_count
        has reached BOXXKITE_WEBHOOK_MAX_DELIVERY_ATTEMPTS), marks the row
        `failed` terminally; otherwise schedules the next retry at
        `next_attempt_at` and leaves status as `pending`."""
        result = await self.db.execute(select(WebhookDelivery).where(WebhookDelivery.id == delivery_id))
        row = result.scalar_one_or_none()
        if row is None:
            return
        row.attempt_count += 1
        row.last_attempt_at = _utcnow()
        row.response_status_code = response_status_code
        row.response_body_truncated = response_body
        row.failure_reason = failure_reason
        if exhausted:
            row.status = "failed"
        else:
            row.next_attempt_at = next_attempt_at
        await self.db.commit()


class MemoryRepository:
    """Account-scoped persistence plus model-independent memory behavior."""

    def __init__(
        self,
        db: AsyncSession,
        embedding_provider: EmbeddingProvider | None = None,
        *,
        reranker_provider: RerankerProvider | None = None,
        embedding_model_id: str | None = None,
        embedding_dimensions: int | None = None,
    ):
        self.db = db
        self.embedding_provider = embedding_provider
        self.reranker_provider = reranker_provider
        self.embedding_model_id = (
            embedding_model_id or settings.BOXXKITE_MEMORY_EMBEDDING_MODEL_ID
        )
        self.vector_store = (
            MemoryVectorStore(
                db,
                embedding_provider,
                model_id=self.embedding_model_id,
                dimensions=embedding_dimensions or settings.BOXXKITE_MEMORY_EMBEDDING_DIMENSIONS,
            )
            if embedding_provider is not None
            else None
        )

    async def remember(
        self,
        *,
        account_id: str,
        scope: str,
        kind: str,
        content: str,
        metadata: dict | None,
        source_session_id: str | None,
        expires_at: datetime | None,
        source_content: str | None = None,
        document_date: datetime | None = None,
        event_dates: list[str] | None = None,
        importance: float = 0.5,
        _commit: bool = True,
        _add_relations: bool = True,
        _embed: bool = True,
    ) -> MemoryRecord:
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        result = await self.db.execute(
            select(MemoryRecord).where(
                MemoryRecord.account_id == account_id,
                MemoryRecord.scope == scope,
                MemoryRecord.kind == kind,
                MemoryRecord.content_hash == content_hash,
            )
        )
        row = result.scalar_one_or_none()
        now = _utcnow()
        if row is None:
            values = dict(
                id=_new_uuid(),
                account_id=account_id,
                scope=scope,
                kind=kind,
                content=content,
                metadata_json=metadata,
                source_session_id=source_session_id,
                content_hash=content_hash,
                created_at=now,
                updated_at=now,
                expires_at=expires_at,
                source_content=source_content,
                document_date=document_date,
                event_dates_json=dedupe_strings(event_dates or []),
                importance=max(0.0, min(1.0, importance)),
            )
            dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
            conflict_columns = ["account_id", "scope", "kind", "content_hash"]
            if dialect == "postgresql":
                statement = postgresql_insert(MemoryRecord).values(**values).on_conflict_do_nothing(
                    index_elements=conflict_columns
                )
                await self.db.execute(statement)
            elif dialect == "sqlite":
                statement = sqlite_insert(MemoryRecord).values(**values).on_conflict_do_nothing(
                    index_elements=conflict_columns
                )
                await self.db.execute(statement)
            else:
                self.db.add(MemoryRecord(**values))
                await self.db.flush()
            result = await self.db.execute(
                select(MemoryRecord).where(
                    MemoryRecord.account_id == account_id,
                    MemoryRecord.scope == scope,
                    MemoryRecord.kind == kind,
                    MemoryRecord.content_hash == content_hash,
                )
            )
            row = result.scalar_one()

        row.metadata_json = metadata
        row.source_session_id = source_session_id
        row.updated_at = now
        row.expires_at = expires_at
        row.source_content = source_content or row.source_content
        row.document_date = document_date or row.document_date
        row.event_dates_json = dedupe_strings((row.event_dates_json or []) + (event_dates or []))
        row.importance = max(row.importance, max(0.0, min(1.0, importance)))

        await self.db.flush()
        if _add_relations:
            await self._add_related_edges(account_id=account_id, row=row)
        if _commit:
            await self.db.commit()
            await self.db.refresh(row)
            if _embed:
                row = (await self._persist_embeddings(account_id=account_id, rows=[row]))[0]
        return row

    async def ingest(
        self,
        *,
        account_id: str,
        scope: str,
        content: str,
        kind: str | None,
        metadata: dict | None,
        source_session_id: str | None,
        expires_at: datetime | None,
        document_date: datetime | None,
    ) -> list[MemoryRecord]:
        candidates = extract_memories(
            content,
            requested_kind=kind,
            document_date=document_date,
        )
        if len(candidates) > 1 and len(content) <= 8 * 1024:
            candidates.insert(
                0,
                ExtractedMemory(
                    content=" ".join(content.split()),
                    kind=kind or "fact",
                    event_dates=dedupe_strings(
                        date for candidate in candidates for date in candidate.event_dates
                    ),
                    importance=max(candidate.importance for candidate in candidates),
                ),
            )
        rows: list[MemoryRecord] = []
        for candidate in candidates:
            rows.append(
                await self.remember(
                    account_id=account_id,
                    scope=scope,
                    kind=candidate.kind,
                    content=candidate.content,
                    metadata=metadata,
                    source_session_id=source_session_id,
                    expires_at=expires_at,
                    source_content=candidate.content,
                    document_date=document_date,
                    event_dates=candidate.event_dates,
                    importance=candidate.importance,
                    _commit=False,
                    _add_relations=False,
                    _embed=False,
                )
            )
        for row in {row.id: row for row in rows}.values():
            await self._add_related_edges(account_id=account_id, row=row)
        await self.db.commit()
        return await self._persist_embeddings(account_id=account_id, rows=rows)

    async def import_for_account(
        self, *, account_id: str, memories: list[dict],
        relations: list[dict] | None = None,
        versioned_ids: set[str] | None = None,
    ) -> list[MemoryRecord]:
        rows: list[MemoryRecord] = []
        id_map: dict[str, str] = {}
        for memory in memories:
            row = await self.remember(
                account_id=account_id,
                scope=memory["scope"],
                kind=memory["kind"],
                content=memory["content"],
                metadata=memory.get("metadata"),
                source_session_id=memory.get("source_session_id"),
                expires_at=memory.get("expires_at"),
                source_content=memory.get("source_content"),
                document_date=memory.get("document_date"),
                event_dates=memory.get("event_dates"),
                importance=memory.get("importance", 0.5),
                _commit=False,
                _add_relations=False,
                _embed=False,
            )
            rows.append(row)
            if memory.get("id"):
                id_map[memory["id"]] = row.id
        restored_ids: set[str] = set()
        for memory, row in zip(memories, rows):
            if versioned_ids and memory.get("id") in versioned_ids:
                restored_ids.add(row.id)
                if memory.get("created_at") is not None:
                    row.created_at = _as_utc(memory["created_at"])
                if memory.get("updated_at") is not None:
                    row.updated_at = _as_utc(memory["updated_at"])
                cutoff = memory["superseded_at"]
                row.superseded_at = _as_utc(cutoff) if cutoff is not None else None
                replacement = id_map.get(memory.get("superseded_by_id"))
                row.superseded_by_id = (
                    replacement if cutoff is not None and replacement != row.id else None
                )
        for relation in relations or []:
            source_id = id_map.get(relation.get("source_memory_id"))
            target_id = id_map.get(relation.get("target_memory_id"))
            if not source_id or not target_id or source_id == target_id:
                continue
            existing = await self.db.execute(
                select(MemoryRelation).where(
                    MemoryRelation.account_id == account_id,
                    MemoryRelation.source_memory_id == source_id,
                    MemoryRelation.target_memory_id == target_id,
                    MemoryRelation.relation_type == relation["relation_type"],
                )
            )
            if existing.scalar_one_or_none() is None:
                self.db.add(
                    MemoryRelation(
                        account_id=account_id,
                        source_memory_id=source_id,
                        target_memory_id=target_id,
                        relation_type=relation["relation_type"],
                        confidence=relation.get("confidence", 0.5),
                    )
                )
        for row in {row.id: row for row in rows}.values():
            # The graph between exported rows is already in the backup. Running
            # the classifier again would make import order look like history.
            await self._add_related_edges(
                account_id=account_id, row=row,
                exclude_ids=restored_ids if row.id in restored_ids else None,
            )
        await self.db.commit()
        return await self._persist_embeddings(account_id=account_id, rows=rows)

    async def _persist_embeddings(
        self, *, account_id: str, rows: list[MemoryRecord]
    ) -> list[MemoryRecord]:
        if self.vector_store is None or not rows:
            return rows
        unique_rows = list({row.id: row for row in rows}.values())
        row_ids = [row.id for row in rows]
        unique_row_ids = [row.id for row in unique_rows]
        embedding_inputs = [(row.id, row.content) for row in unique_rows]
        try:
            await self.vector_store.upsert_many(
                account_id=account_id,
                memories=embedding_inputs,
            )
            await self.db.commit()
            return rows
        except Exception:
            logger.warning(
                "Memory embedding failed; durable memory remains available to lexical recall",
                exc_info=True,
            )
            await self.db.rollback()
            result = await self.db.execute(
                select(MemoryRecord).where(
                    MemoryRecord.account_id == account_id,
                    MemoryRecord.id.in_(unique_row_ids),
                )
            )
            persisted = {row.id: row for row in result.scalars().all()}
            return [persisted[row_id] for row_id in row_ids]

    async def metrics_for_account(self, *, account_id: str, scope: str | None) -> dict:
        filters = [
            MemoryRecord.account_id == account_id,
            _memory_is_live(),
            MemoryRecord.superseded_at.is_(None),
        ]
        if scope is not None:
            filters.append(MemoryRecord.scope == scope)
        result = await self.db.execute(
            select(MemoryRecord.kind, func.count())
            .where(*filters)
            .group_by(MemoryRecord.kind)
        )
        by_kind = {kind: count for kind, count in result.all()}
        embedded_result = await self.db.execute(
            select(func.count())
            .select_from(MemoryEmbedding)
            .join(MemoryRecord, MemoryRecord.id == MemoryEmbedding.memory_id)
            .where(
                *filters,
                MemoryEmbedding.account_id == account_id,
                MemoryEmbedding.model_id == self.embedding_model_id,
            )
        )
        total = sum(by_kind.values())
        embedded = int(embedded_result.scalar_one())
        return {
            "total_memories": total,
            "by_kind": by_kind,
            "embedded_memories": embedded,
            "embedding_coverage": round(embedded / total, 6) if total else 0.0,
            "embedding_model_id": self.embedding_model_id,
        }

    async def _add_related_edges(
        self, *, account_id: str, row: MemoryRecord, exclude_ids: set[str] | None = None
    ) -> None:
        query = select(MemoryRecord).where(
            MemoryRecord.account_id == account_id,
            MemoryRecord.scope == row.scope,
            MemoryRecord.id != row.id,
            _memory_is_live(),
        )
        if exclude_ids:
            query = query.where(MemoryRecord.id.not_in(exclude_ids))
        result = await self.db.execute(query.order_by(MemoryRecord.updated_at.desc()).limit(100))
        others = result.scalars().all()
        entity_frequency: dict[str, int] = {}
        multiword_entity_tokens: set[str] = set()
        for candidate in [row, *others]:
            entities = named_entity_phrases(candidate.content)
            for entity in entities:
                entity_frequency[entity] = entity_frequency.get(entity, 0) + 1
                if " " in entity:
                    multiword_entity_tokens.update(entity.split())
        for other in others:
            similarity = jaccard_similarity(row.content, other.content)
            shared_entities = {
                entity
                for entity in named_entity_phrases(row.content)
                & named_entity_phrases(other.content)
                if (
                    " " in entity
                    or entity not in multiword_entity_tokens
                    or entity_frequency.get(entity, 0) <= 3
                )
            }
            edge_type = relation_type(row.content, other.content)
            threshold = 0.25 if edge_type == "updates" else 0.45
            if similarity < threshold and not shared_entities:
                continue
            if similarity < threshold:
                edge_type = "related"
            confidence = max(
                similarity,
                min(1.0, 0.35 + 0.15 * len(shared_entities)) if shared_entities else 0.0,
            )
            existing = await self.db.execute(
                select(MemoryRelation).where(
                    MemoryRelation.account_id == account_id,
                    MemoryRelation.source_memory_id == row.id,
                    MemoryRelation.target_memory_id == other.id,
                    MemoryRelation.relation_type == edge_type,
                )
            )
            if existing.scalar_one_or_none() is None:
                self.db.add(
                    MemoryRelation(
                        account_id=account_id,
                        source_memory_id=row.id,
                        target_memory_id=other.id,
                        relation_type=edge_type,
                        confidence=round(confidence, 4),
                    )
                )
            if edge_type == "updates" and _as_utc(other.updated_at) <= _as_utc(row.updated_at):
                other.superseded_at = row.updated_at
                other.superseded_by_id = row.id

    async def get_for_account(
        self, *, account_id: str, memory_id: str, include_expired: bool = False
    ) -> MemoryRecord | None:
        filters = [MemoryRecord.id == memory_id, MemoryRecord.account_id == account_id]
        if not include_expired:
            filters.append(_memory_is_live())
        result = await self.db.execute(select(MemoryRecord).where(*filters))
        return result.scalar_one_or_none()

    async def list_for_account(
        self,
        *,
        account_id: str,
        scope: str | None,
        limit: int,
        offset: int,
        include_superseded: bool = False,
    ) -> list[MemoryRecord]:
        query = select(MemoryRecord).where(
            MemoryRecord.account_id == account_id,
            _memory_is_live(),
        )
        if not include_superseded:
            query = query.where(MemoryRecord.superseded_at.is_(None))
        if scope is not None:
            query = query.where(MemoryRecord.scope == scope)
        result = await self.db.execute(
            query.order_by(MemoryRecord.updated_at.desc()).limit(limit).offset(offset)
        )
        return list(result.scalars().all())

    async def search(
        self, *, account_id: str, query_text: str, scope: str | None, limit: int
    ) -> list[tuple[MemoryRecord, float]]:
        candidates_by_id: dict[str, MemoryRecord] = {}
        semantic_scores: dict[str, float] = {}
        include_superseded = query_requests_history(query_text)
        graph_intent = query_requires_graph(query_text)
        if self.vector_store is not None:
            try:
                vector_hits = await self.vector_store.search(
                    account_id=account_id,
                    query_text=query_text,
                    scope=scope,
                    limit=min(max(limit * 10, 50), 500),
                    include_superseded=include_superseded or graph_intent,
                )
                candidates_by_id.update({hit.memory.id: hit.memory for hit in vector_hits})
                semantic_scores.update({hit.memory.id: hit.score for hit in vector_hits})
            except Exception:
                logger.warning(
                    "Memory vector search failed; continuing with lexical recall",
                    exc_info=True,
                )
                await self.db.rollback()

        query_filters = [MemoryRecord.account_id == account_id, _memory_is_live()]
        if not include_superseded:
            query_filters.append(MemoryRecord.superseded_at.is_(None))
        query = select(MemoryRecord).where(*query_filters)
        if scope is not None:
            query = query.where(MemoryRecord.scope == scope)
        candidate_limit = min(max(limit * 20, 100), 1_000)
        dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
        search_views = query_variants(query_text)
        tokens = sorted(
            {token for view in search_views for token in meaningful_tokens(view)},
            key=len,
            reverse=True,
        )[:24]
        if dialect == "postgresql" and tokens:
            document = func.to_tsvector("simple", MemoryRecord.content)
            text_queries = [
                func.websearch_to_tsquery("simple", view) for view in search_views
            ]
            text_query = func.websearch_to_tsquery("simple", query_text)
            query = query.where(
                or_(*(document.op("@@")(candidate) for candidate in text_queries))
            ).order_by(
                func.ts_rank_cd(document, text_query).desc(),
                MemoryRecord.updated_at.desc(),
            )
        elif tokens:
            lowered_content = func.lower(MemoryRecord.content)
            token_matches = [lowered_content.contains(token) for token in tokens]
            token_coverage = sum(
                (case((matched, 1), else_=0) for matched in token_matches),
                start=case((token_matches[0], 0), else_=0),
            )
            normalized_phrase = " ".join(query_text.lower().split())
            phrase_match = case(
                (lowered_content.contains(normalized_phrase), len(tokens) + 1),
                else_=0,
            )
            query = query.where(or_(*token_matches)).order_by(
                phrase_match.desc(),
                token_coverage.desc(),
                MemoryRecord.updated_at.desc(),
            )
        else:
            query = None
        if query is not None:
            result = await self.db.execute(query.limit(candidate_limit))
            candidates_by_id.update({row.id: row for row in result.scalars().all()})
        query_entities = graph_link_phrases(query_text)
        entity_tokens = {
            token for entity in query_entities if " " in entity for token in entity.split()
        }
        specific_entities = {
            entity
            for entity in query_entities
            if " " in entity or entity not in entity_tokens
        }
        if specific_entities:
            entity_filters = [
                func.lower(MemoryRecord.content).contains(entity)
                for entity in specific_entities
            ]
            entity_query = select(MemoryRecord).where(
                *query_filters,
                or_(*entity_filters),
            )
            if scope is not None:
                entity_query = entity_query.where(MemoryRecord.scope == scope)
            entity_result = await self.db.execute(entity_query.limit(500))
            candidates_by_id.update({row.id: row for row in entity_result.scalars().all()})
        query_terms = set(meaningful_tokens(query_text))
        normalized_query = " ".join(query_text.casefold().split())

        def candidate_priority(row: MemoryRecord) -> tuple[float, float, float, float, str]:
            content = str(row.content)
            content_terms = set(meaningful_tokens(content))
            anchor_coverage = len(query_terms & content_terms) / max(1, len(query_terms))
            phrase_match = float(normalized_query in " ".join(content.casefold().split()))
            entity_coverage = float(bool(query_entities & graph_link_phrases(content)))
            semantic = semantic_scores.get(row.id, 0.0)
            return (anchor_coverage, phrase_match, entity_coverage, semantic, str(row.id))

        if len(candidates_by_id) > 2_000:
            candidates = sorted(
                candidates_by_id.values(),
                key=candidate_priority,
                reverse=True,
            )[:2_000]
        else:
            candidates = list(candidates_by_id.values())
        candidate_ids = {row.id for row in candidates}
        relations: list[MemoryRelation] = []
        if candidate_ids:
            relation_result = await self.db.execute(
                select(MemoryRelation)
                .where(
                    MemoryRelation.account_id == account_id,
                    (MemoryRelation.source_memory_id.in_(candidate_ids))
                    | (MemoryRelation.target_memory_id.in_(candidate_ids)),
                )
                .order_by(MemoryRelation.confidence.desc())
                .limit(5_000)
            )
            relations = list(relation_result.scalars().all())
            neighbor_ids = {
                memory_id
                for edge in relations
                for memory_id in (edge.source_memory_id, edge.target_memory_id)
                if memory_id not in candidate_ids
            }
            remaining = 2_000 - len(candidates)
            if neighbor_ids and remaining > 0:
                neighbor_filters = [
                    MemoryRecord.account_id == account_id,
                    MemoryRecord.id.in_(neighbor_ids),
                    _memory_is_live(),
                ]
                if not include_superseded and not graph_intent:
                    neighbor_filters.append(MemoryRecord.superseded_at.is_(None))
                neighbor_query = select(MemoryRecord).where(*neighbor_filters)
                if scope is not None:
                    neighbor_query = neighbor_query.where(MemoryRecord.scope == scope)
                neighbor_result = await self.db.execute(neighbor_query.limit(remaining))
                candidates.extend(neighbor_result.scalars().all())

        retrieval_limit = min(max(limit * 5, 50), 100)
        retrieved = await retrieve_memories(
            candidates,
            query_text,
            limit=retrieval_limit,
            scope=scope,
            relations=relations,
            precomputed_semantic_scores=semantic_scores,
            now=_utcnow(),
            candidate_limit=max(1, len(candidates)),
        ) if candidates else []
        if graph_intent and not include_superseded and retrieved:
            live_candidates = [
                row for row in candidates if row.superseded_at is None
            ]
            if len(live_candidates) < len(candidates):
                live_retrieved = await retrieve_memories(
                    live_candidates,
                    query_text,
                    limit=1,
                    scope=scope,
                    relations=relations,
                    precomputed_semantic_scores=semantic_scores,
                    now=_utcnow(),
                    candidate_limit=max(1, len(live_candidates)),
                ) if live_candidates else []
                retrieved = merge_live_and_expanded_results(
                    live_retrieved, retrieved
                )
        if self.reranker_provider is not None and retrieved and not query_requires_graph(query_text):
            rerank_candidates = retrieved[: settings.BOXXKITE_MEMORY_RERANKER_CANDIDATES]
            try:
                rerank_scores = await self.reranker_provider.rerank(
                    query_text,
                    [
                        (result.memory_id, str(result.memory.content))
                        for result in rerank_candidates
                    ],
                )
                if rerank_scores:
                    reranked = []
                    for result in retrieved:
                        blended_score = min(
                            1.0,
                            0.25 * float(rerank_scores.get(result.memory_id, result.score))
                            + 0.75 * result.score,
                        )
                        reranked.append(replace(result, score=blended_score))
                    reranked.sort(key=lambda result: (-result.score, result.memory_id))
                    retrieved = reranked
            except Exception:
                logger.warning(
                    "Memory reranking failed; continuing with hybrid retrieval",
                    exc_info=True,
                )
        retrieved = retrieved[:limit]
        now = _utcnow()
        selected = [(result.memory, round(result.score, 6)) for result in retrieved]
        for row, _score in selected:
            row.access_count += 1
            row.last_accessed_at = now
        if selected:
            await self.db.commit()
        return selected

    async def profile(
        self, *, account_id: str, scope: str | None, limit: int
    ) -> tuple[list[MemoryRecord], list[MemoryRecord]]:
        query = select(MemoryRecord).where(
            MemoryRecord.account_id == account_id,
            _memory_is_live(),
            MemoryRecord.superseded_at.is_(None),
        )
        if scope is not None:
            query = query.where(MemoryRecord.scope == scope)
        result = await self.db.execute(query.order_by(MemoryRecord.updated_at.desc()).limit(limit * 4))
        rows = list(result.scalars().all())
        static = [row for row in rows if row.kind in {"fact", "preference", "instruction"}][:limit]
        dynamic = [row for row in rows if row.kind in {"goal", "note", "summary"}][:limit]
        return static, dynamic

    async def relations_for_account(
        self, *, account_id: str, memory_id: str, limit: int
    ) -> list[MemoryRelation]:
        result = await self.db.execute(
            select(MemoryRelation)
            .join(MemoryRecord, MemoryRecord.id == MemoryRelation.target_memory_id)
            .where(
                MemoryRelation.account_id == account_id,
                MemoryRelation.source_memory_id == memory_id,
                _memory_is_live(),
            )
            .order_by(MemoryRelation.confidence.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def export_for_account(self, *, account_id: str, scope: str | None) -> dict[str, list[dict]]:
        rows = await self.list_for_account(
            account_id=account_id,
            scope=scope,
            limit=10_000,
            offset=0,
            include_superseded=True,
        )
        ids = {row.id for row in rows}
        result = await self.db.execute(
            select(MemoryRelation).where(
                MemoryRelation.account_id == account_id,
                MemoryRelation.source_memory_id.in_(ids or {""}),
                MemoryRelation.target_memory_id.in_(ids or {""}),
            )
        )
        return {
            "memories": [_memory_export(row) for row in rows],
            "relations": [_relation_export(row) for row in result.scalars().all()],
        }

    async def forget(self, *, account_id: str, memory_id: str) -> bool:
        row = await self.get_for_account(account_id=account_id, memory_id=memory_id, include_expired=True)
        if row is None:
            return False
        await self.db.execute(
            delete(MemoryRelation).where(
                MemoryRelation.account_id == account_id,
                (MemoryRelation.source_memory_id == memory_id) | (MemoryRelation.target_memory_id == memory_id),
            )
        )
        await self.db.delete(row)
        await self.db.commit()
        return True


def _memory_export(row: MemoryRecord) -> dict:
    return {
        "id": row.id,
        "scope": row.scope,
        "kind": row.kind,
        "content": row.content,
        "metadata": row.metadata_json or {},
        "source_session_id": row.source_session_id,
        "source_content": row.source_content,
        "document_date": row.document_date.isoformat() if row.document_date else None,
        "event_dates": row.event_dates_json or [],
        "importance": row.importance,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "superseded_at": row.superseded_at.isoformat() if row.superseded_at else None,
        "superseded_by_id": row.superseded_by_id,
    }


def _relation_export(row: MemoryRelation) -> dict:
    return {
        "source_memory_id": row.source_memory_id,
        "target_memory_id": row.target_memory_id,
        "relation_type": row.relation_type,
        "confidence": row.confidence,
    }


def _memory_is_live():
    return (MemoryRecord.expires_at.is_(None)) | (MemoryRecord.expires_at > _utcnow())
