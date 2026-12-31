from __future__ import annotations

import asyncio

import pytest

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_ACCOUNTS = ("overlap-a", "overlap-b")
_OWNER = {"api_key_id": None, "instance_id": "one", "lease_ttl_seconds": 60}


async def _add_accounts() -> None:
    token = TokenEncryptor().encrypt("unused")
    async with SessionLocal() as db:
        for name in _ACCOUNTS:
            db.add(
                Account(
                    id=name,
                    email=f"{name}@example.com",
                    plan_type="plus",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
        await db.commit()


async def test_a_turn_registered_while_its_session_moves_account_never_deadlocks(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)

    async def claim(account_id: str):
        return await coordinator.claim_live_session(
            session_key_kind="turn_state",
            session_key_value="overlap",
            account_id=account_id,
            model="m",
            service_tier=None,
            latest_turn_state=None,
            latest_response_id=None,
            allow_takeover=True,
            **_OWNER,
        )

    held = await claim(_ACCOUNTS[0])
    for number in range(1, 61):

        async def register():
            await coordinator.register_turn_state(
                session_id=held.session_id, owner_epoch=held.owner_epoch, turn_state="turn", **_OWNER
            )

        await register()
        moved, *_ = await asyncio.gather(claim(_ACCOUNTS[number % 2]), register(), register())
        assert moved.account_id == _ACCOUNTS[number % 2]
        held = moved
