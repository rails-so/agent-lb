from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal, engine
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


async def _claim(coordinator: DurableBridgeSessionCoordinator, account_id: str, key: str = "overlap"):
    return await coordinator.claim_live_session(
        session_key_kind="turn_state",
        session_key_value=key,
        account_id=account_id,
        model="m",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
        **_OWNER,
    )


async def test_closing_an_old_connection_keeps_its_replacement_registered(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    old = await _claim(coordinator, _ACCOUNTS[0])
    replacement = await _claim(coordinator, _ACCOUNTS[0])

    async def close(connection):
        return await coordinator.release_live_session(
            session_id=connection.session_id, instance_id="one", owner_epoch=connection.owner_epoch, draining=False
        )

    assert (await close(old)).owner_instance_id == "one"
    for _ in range(60):
        replacement, _ = await asyncio.gather(_claim(coordinator, _ACCOUNTS[0]), close(replacement))
        assert replacement.owner_instance_id == "one"
    assert (await close(replacement)).owner_instance_id is None


async def test_a_turn_registered_while_its_session_moves_account_never_deadlocks(client):
    await _add_accounts()
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)

    held = await _claim(coordinator, _ACCOUNTS[0])
    for number in range(1, 61):

        async def register():
            await coordinator.register_turn_state(
                session_id=held.session_id, owner_epoch=held.owner_epoch, turn_state="turn", **_OWNER
            )

        await register()
        moved, *_ = await asyncio.gather(_claim(coordinator, _ACCOUNTS[number % 2]), register(), register())
        assert moved.account_id == _ACCOUNTS[number % 2]
        held = moved


async def test_simultaneous_claims_take_one_database_connection_each(client):
    await _add_accounts()
    small = create_async_engine(engine.url, pool_size=1, max_overflow=0, pool_timeout=3)
    checkouts = []
    event.listen(small.sync_engine, "checkout", lambda *_: checkouts.append(1))
    try:
        coordinator = DurableBridgeSessionCoordinator(async_sessionmaker(small, expire_on_commit=False))
        for epoch in (1, 2):
            claims = await asyncio.gather(*(_claim(coordinator, _ACCOUNTS[0], f"key-{n}") for n in range(8)))
            assert [claim.owner_epoch for claim in claims] == [epoch] * 8
        assert len(checkouts) == 16
    finally:
        await small.dispose()
