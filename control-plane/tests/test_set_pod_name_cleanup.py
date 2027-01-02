"""Regression test: reservation row is deleted when set_pod_name fails after pod creation."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from control_plane import db as db_module
from control_plane.repository import AccountRepository, SandboxSessionRepository
from control_plane.usage_policy import UsagePolicy
from conftest import FakeSandboxManager, signup_and_get_api_key


async def test_set_pod_name_failure_cleans_up_pod_and_reservation_row(client, fake_manager: FakeSandboxManager):
    await signup_and_get_api_key(client, "pod-name-fail@example.com")

    async with db_module.get_session_factory()() as db:
        account = await AccountRepository(db).get_by_email("pod-name-fail@example.com")
        assert account is not None
        sessions = SandboxSessionRepository(db)
        policy = UsagePolicy(fake_manager, sessions)

        original_set_pod_name = sessions.set_pod_name
        sessions.set_pod_name = AsyncMock(side_effect=RuntimeError("db blip"))
        try:
            with pytest.raises(RuntimeError, match="db blip"):
                await policy.create_session(account, label="test-leak")
        finally:
            sessions.set_pod_name = original_set_pod_name

        # Pod must have been torn down AND reservation row deleted.
        assert len(fake_manager.destroyed) == 1
        created_id = fake_manager.destroyed[0]
        assert created_id not in fake_manager.created
        assert await sessions.count_active_for_account(account.id) == 0
        assert await sessions.get_for_account(session_id=created_id, account_id=account.id) is None
