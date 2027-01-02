"""Hash-chain verifier for `exec_log_entries` -- the control-plane analog of
`boxxkite.audit.HashChainedSQLiteAuditSink.verify_chain` (GitHub issue #136,
`docs/TAMPER-EVIDENT-AUDIT-DESIGN.md`). Reuses `boxxkite.audit`'s shared
`ChainRow`/`verify_chain_rows`/hash formula so both audit surfaces (this
Postgres-backed table and the self-hosted `SQLiteAuditSink`) are provably
running the exact same algorithm, not two independent reimplementations
that could quietly drift apart.

The write side lives in `ExecLogEntryRepository.create` (computes and
persists `row_hash`/`prev_hash` in the same INSERT as the row); this module
is read-only verification, used by `scripts/verify_exec_log_chain.py` and
directly importable for a future admin-facing convenience endpoint (design
doc §7 -- deliberately not the primary verification artifact; an external
auditor should verify an *exported* copy of the rows, not ask the same
service that wrote them "are your own logs valid?").
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxxkite.audit import GENESIS_HASH, ChainRow, ChainVerificationResult, verify_chain_rows

from .models_orm import ExecLogEntry


def canonical_started_at(started_at: datetime) -> str:
    """Deterministic serialization of `started_at` for the hash chain.

    Normalizes away tzinfo before formatting so the same instant hashes
    identically regardless of round-trip: Postgres' `TIMESTAMPTZ` preserves
    tzinfo on read-back, but SQLite's `DateTime(timezone=True)` does not
    (verified directly -- a tz-aware `datetime` written to this column comes
    back naive after a commit+refresh or a fresh query). Without this
    normalization, the exact same row would hash differently at write time
    (tz-aware `started_at`, from `_utcnow()`) than at verify time (naive
    `started_at`, read back from a SQLite-backed deployment), which would
    look identical to real tampering. `docs/TAMPER-EVIDENT-AUDIT-DESIGN.md`
    §4 requires the canonical serialization to be reproducible "years later
    on a different machine" -- this is the same requirement applied to a
    same-machine, cross-backend round-trip.
    """
    if started_at.tzinfo is not None:
        started_at = started_at.astimezone(timezone.utc).replace(tzinfo=None)
    return started_at.isoformat()


def _to_chain_row(row: ExecLogEntry) -> ChainRow:
    return ChainRow(
        row_id=row.id,
        session_id=row.session_id,
        row_hash=row.row_hash,
        prev_hash=row.prev_hash,
        canonical_fields={
            "id": row.id,
            "session_id": row.session_id,
            "account_id": row.account_id,
            "source": row.source,
            "operation": row.operation,
            "detail": row.detail,
            "exit_code": row.exit_code,
            "output_truncated": row.output_truncated,
            "started_at": canonical_started_at(row.started_at),
            "duration_ms": row.duration_ms,
        },
    )


def _order_session_rows_by_chain(rows: list[ExecLogEntry]) -> list[ExecLogEntry]:
    """Order one session's rows by following `prev_hash` -> `row_hash` links
    from `GENESIS_HASH` rather than relying on `(started_at, id)`.

    Rows are chained at write time (when an operation finishes), so two
    overlapping commands or two rows with tied `started_at` timestamps can
    sit in a different order than `(started_at, id)`. Following the hash
    links reconstructs the actual write order without changing the schema
    or touching legacy unhashed rows.

    Any forks (two rows sharing the same `prev_hash`) are placed adjacent
    so `verify_chain_rows` reports the duplicate link immediately, and any
    unreachable rows (deleted predecessor, corrupted `prev_hash`, or cycle)
    are appended in their original `(started_at, id)` order so
    `verify_chain_rows` still catches and reports them.
    """
    unhashed: list[ExecLogEntry] = []
    by_prev: dict[str | None, list[ExecLogEntry]] = defaultdict(list)
    chained: list[ExecLogEntry] = []

    for row in rows:
        if row.row_hash is None:
            unhashed.append(row)
        else:
            chained.append(row)
            by_prev[row.prev_hash].append(row)

    ordered: list[ExecLogEntry] = list(unhashed)
    visited: set[str] = set()
    cursor: str | None = GENESIS_HASH

    while True:
        children = [r for r in by_prev.get(cursor, ()) if r.id not in visited]
        if not children:
            break
        first = children[0]
        ordered.append(first)
        visited.add(first.id)
        for fork in children[1:]:
            ordered.append(fork)
            visited.add(fork.id)
        cursor = first.row_hash

    for row in chained:
        if row.id not in visited:
            ordered.append(row)
            visited.add(row.id)

    return ordered


async def verify_exec_log_chain(
    db: AsyncSession, *, session_id: str | None = None
) -> ChainVerificationResult:
    """Recompute `exec_log_entries`' hash chain and compare against stored
    `row_hash`/`prev_hash`. `session_id=None` verifies every session in this
    database, each independently (docs/TAMPER-EVIDENT-AUDIT-DESIGN.md §5 --
    chain scope is per-session, never global or per-account, matching this
    table's existing cascade-delete-per-session behavior).
    """
    query = select(ExecLogEntry)
    if session_id is not None:
        query = query.where(ExecLogEntry.session_id == session_id)
    query = query.order_by(ExecLogEntry.session_id, ExecLogEntry.started_at, ExecLogEntry.id)
    result = await db.execute(query)
    rows = result.scalars().all()

    grouped: dict[str, list[ExecLogEntry]] = defaultdict(list)
    for row in rows:
        grouped[row.session_id].append(row)

    ordered_rows: list[ExecLogEntry] = []
    for session_rows in grouped.values():
        ordered_rows.extend(_order_session_rows_by_chain(session_rows))

    return verify_chain_rows([_to_chain_row(row) for row in ordered_rows])
