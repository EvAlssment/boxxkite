"""Regression test: repeated destroy_session() is idempotent and emits one webhook."""

from __future__ import annotations

from sqlalchemy import select

from control_plane import db as db_module
from control_plane.models_orm import SandboxSession, WebhookDelivery, WebhookSubscription
from control_plane.repository import AccountRepository, SandboxSessionRepository
from control_plane.usage_policy import UsagePolicy
from conftest import FakeSandboxManager, signup_and_get_api_key


async def test_repeated_destroy_session_preserves_metadata_and_single_webhook(
    client, fake_manager: FakeSandboxManager
):
    await signup_and_get_api_key(client, "idempotent-destroy@example.com")

    async with db_module.get_session_factory()() as db:
        account = await AccountRepository(db).get_by_email("idempotent-destroy@example.com")
        assert account is not None

        db.add(
            WebhookSubscription(
                account_id=account.id,
                url="https://example.com/hook",
                event_types=["sandbox.destroyed"],
                ciphertext="dummy-ciphertext",
                nonce="dummy-nonce",
                wrapped_data_key="dummy-key",
                encryption_key_id="local-dev-key",
                is_active=True,
            )
        )
        await db.commit()

        sessions = SandboxSessionRepository(db)
        policy = UsagePolicy(fake_manager, sessions)
        row, _ = await policy.create_session(account, label="race-test")

        # First teardown wins.
        await policy.destroy_session(row, reason="caller_requested")

        first_state = await db.execute(
            select(SandboxSession).where(SandboxSession.id == row.id)
        )
        first_row = first_state.scalar_one()
        await db.refresh(first_row)
        first_duration = first_row.duration_seconds
        first_destroyed_at = first_row.destroyed_at
        assert first_row.destroyed_reason == "caller_requested"
        assert first_destroyed_at is not None

        # Second teardown using the stale active row must be a no-op.
        await policy.destroy_session(row, reason="max_session_minutes_exceeded")

        await db.refresh(first_row)
        assert first_row.destroyed_reason == "caller_requested"
        assert first_row.duration_seconds == first_duration
        assert first_row.destroyed_at == first_destroyed_at

        deliveries = await db.execute(
            select(WebhookDelivery).where(
                WebhookDelivery.account_id == account.id,
                WebhookDelivery.event_type == "sandbox.destroyed",
            )
        )
        assert len(deliveries.scalars().all()) == 1
