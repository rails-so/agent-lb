from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, HttpBridgeSessionState, StickySessionKind
from app.db.session import SessionLocal
from app.db.session_models import HttpBridgeSessionAlias, HttpBridgeSessionRecord, StickySession
from app.modules.accounts.repository import AccountsRepository
from app.modules.federation.sticky_pin_store import StickyPinStore
from app.modules.proxy.anthropic_thread_anchor import ThreadAnchor
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator
from app.modules.proxy.sticky_repository import StickySessionsRepository, touch_sticky_session
from app.modules.sticky_sessions.cleanup_scheduler import StickySessionCleanupScheduler

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_ACCOUNT = "cleanup"
_OWNER = {"api_key_id": None, "instance_id": "one"}
_LEASE = {**_OWNER, "lease_ttl_seconds": 60}


async def _add_account() -> None:
    token = TokenEncryptor().encrypt("unused")
    async with SessionLocal() as db:
        db.add(
            Account(
                id=_ACCOUNT,
                email="cleanup@example.invalid",
                plan_type="plus",
                access_token_encrypted=token,
                refresh_token_encrypted=token,
                id_token_encrypted=token,
                last_refresh=utcnow(),
                status=AccountStatus.ACTIVE,
            )
        )
        await db.commit()


async def _add_session(name: str, *, seen: datetime, lease: datetime, state: HttpBridgeSessionState) -> None:
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    session = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value=name,
        lease_ttl_seconds=60,
        account_id=_ACCOUNT,
        model="m",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
        **_OWNER,
    )
    await coordinator.register_session_header(session_id=session.session_id, api_key_id=None, session_header=name)
    async with SessionLocal() as db:
        await db.execute(
            update(HttpBridgeSessionRecord)
            .where(HttpBridgeSessionRecord.id == session.session_id)
            .values(last_seen_at=seen, lease_expires_at=lease, state=state)
        )
        await db.commit()


async def _add_many(count: int, seen: datetime) -> None:
    """Add more unused records than one cleanup batch holds."""
    async with SessionLocal() as db:
        for number in range(count):
            key, digest = f"old handoff {number}", f"{number:064}"
            session = HttpBridgeSessionRecord(
                session_key_kind="session_header",
                session_key_value=key,
                session_key_hash=digest,
                api_key_scope="",
                state=HttpBridgeSessionState.DRAINING,
                last_seen_at=seen,
                lease_expires_at=seen,
            )
            session.aliases = [
                HttpBridgeSessionAlias(
                    alias_kind="session_header", alias_value=key, alias_hash=digest, api_key_scope=""
                )
            ]
            kind = StickySessionKind.CODEX_SESSION
            db.add_all([session, StickySession(key=key, kind=kind, account_id=_ACCOUNT, updated_at=seen)])
        await db.commit()


async def _remaining() -> tuple[set[str], set[str], set[str]]:
    async with SessionLocal() as db:
        columns = (HttpBridgeSessionRecord.session_key_value, HttpBridgeSessionAlias.alias_value, StickySession.key)
        sessions, aliases, affinities = [set((await db.execute(select(column))).scalars()) for column in columns]
        return sessions, aliases, affinities


async def test_cleanup_removes_only_records_that_nobody_can_use(client) -> None:
    await _add_account()
    now = utcnow()
    recent, old = now - timedelta(days=29), now - timedelta(days=31)
    draining, active, closed = (
        HttpBridgeSessionState.DRAINING,
        HttpBridgeSessionState.ACTIVE,
        HttpBridgeSessionState.CLOSED,
    )
    await _add_many(1100, old)
    await _add_session("crashed owner", seen=old, lease=old, state=active)
    await _add_session("closed", seen=now - timedelta(days=1), lease=old, state=closed)
    await _add_session("recent handoff", seen=recent, lease=recent, state=draining)
    await _add_session("owned", seen=old, lease=now + timedelta(minutes=1), state=active)

    async with SessionLocal() as db:
        repository = StickySessionsRepository(db)
        for key, used in {"old": old, "recent": recent, "resumed": old}.items():
            await repository.put(key, _ACCOUNT, kind=StickySessionKind.CODEX_SESSION)
            await db.execute(update(StickySession).where(StickySession.key == key).values(updated_at=used))
        await db.commit()
        kind = StickySessionKind.CODEX_SESSION
        assert await repository.get_account_id("resumed", kind=kind) == _ACCOUNT
        await touch_sticky_session(repository, "resumed", _ACCOUNT, kind=kind, max_age_seconds=None)
        owned = await db.scalar(
            select(HttpBridgeSessionRecord.id).where(HttpBridgeSessionRecord.session_key_value == "owned")
        )
        alias = {"alias_kind": "previous_response_id", "alias_hash": "0" * 64, "api_key_scope": "", "updated_at": old}
        db.add(HttpBridgeSessionAlias(session_id=owned, alias_value="old response", **alias))
        await db.commit()

    for _ in range(2):
        await StickySessionCleanupScheduler(interval_seconds=1, enabled=True)._cleanup_once()
        kept = {"recent handoff", "owned"}
        assert await _remaining() == (kept, kept, {"recent", "resumed"})
    async with SessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(Account)) == 1


async def test_cleanup_keeps_a_response_that_clients_still_continue_from(client) -> None:
    await _add_account()
    now = utcnow()
    await _add_session("branching", seen=now, lease=now, state=HttpBridgeSessionState.ACTIVE)
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    async with SessionLocal() as db:
        session = (await db.execute(select(HttpBridgeSessionRecord))).scalar_one()
        for response in ("branch point", "forgotten"):
            await coordinator.register_previous_response_id(
                session_id=session.id, owner_epoch=session.owner_epoch, response_id=response, **_LEASE
            )
        await db.execute(update(HttpBridgeSessionAlias).values(updated_at=now - timedelta(days=31)))
        await db.commit()

    found = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="new request",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id="branch point",
    )
    assert found is not None and found.account_id == _ACCOUNT
    await StickySessionCleanupScheduler(interval_seconds=1, enabled=True)._cleanup_once()
    assert (await _remaining())[1] == {"branch point"}


async def _clean_affinity(key: str) -> bool:
    await StickySessionCleanupScheduler(interval_seconds=1, enabled=True)._cleanup_once()
    return key in (await _remaining())[2]


async def _add_old_affinity(key: str) -> None:
    async with SessionLocal() as db:
        old = utcnow() - timedelta(days=31)
        db.add(StickySession(key=key, kind=StickySessionKind.CODEX_SESSION, account_id=_ACCOUNT, updated_at=old))
        await db.commit()


async def test_cleanup_keeps_an_affinity_that_another_router_uses(client) -> None:
    await _add_account()
    await _add_old_affinity("shared")
    async with SessionLocal() as db:
        store = StickyPinStore(db)
        [pin] = await store.list_pins(since=None, after_key=None, limit=10)
        used = pin.model_copy(update={"bound_at": utcnow()})
        assert await store.apply([used], seed=False) == 1
        assert await store.apply([used, pin], seed=False) == 0
    assert await _clean_affinity("shared")


async def test_cleanup_keeps_a_claude_thread_that_was_continued(client) -> None:
    @asynccontextmanager
    async def repositories():
        async with SessionLocal() as db:
            yield SimpleNamespace(sticky_sessions=StickySessionsRepository(db), accounts=AccountsRepository(db))

    await _add_account()
    await _add_old_affinity("anthropic-thread:msg_a")
    thread = {"thread": {"type": "continue", "previous_message_id": "msg_a"}}
    account = await ThreadAnchor(SimpleNamespace(model_extra=thread), repositories, enabled=True).pinned()
    assert account is not None and account.id == _ACCOUNT
    assert await _clean_affinity("anthropic-thread:msg_a")
