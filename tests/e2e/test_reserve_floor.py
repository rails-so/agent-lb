from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.core.config.settings import get_settings
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.reserve_guard import kept_for_owner
from app.modules.limit_warmup.constants import _ANTHROPIC_CONTINUOUS_WINDOW
from app.modules.limit_warmup.dispatch import WarmupDispatch
from app.modules.quota_planner.logic import PlannerSettings
from app.modules.quota_planner.warmup import QuotaWarmupService
from app.modules.usage.repository import UsageRepository
from tests.e2e.reserve_support import (
    AGENT,
    DESKTOP,
    FABLE,
    OPUS,
    PROJECTS,
    REGULAR,
    RESERVE,
    Upstream,
    balancer_service,
    refused,
)

__all__ = ["balancer_service"]


@pytest.mark.e2e
def test_agents_stop_at_the_floor_and_projects_do_not(balancer):
    session = str(uuid4())

    balancer.read(REGULAR, 96)
    balancer.read(RESERVE, 5)
    assert balancer.ask(AGENT)[1] == REGULAR
    assert balancer.ask(PROJECTS)[1] == REGULAR

    balancer.read(REGULAR, 100)
    balancer.read(RESERVE, 79)
    balancer.settle()
    assert balancer.ask(AGENT, session=session)[1] == RESERVE
    started, served = balancer.ask(AGENT, session=session, thread={"type": "create"})
    assert served == RESERVE
    resumed = {"type": "continue", "previous_message_id": started.json()["id"]}
    assert balancer.ask(AGENT, thread=resumed)[1] == RESERVE

    balancer.read(RESERVE, 80)
    balancer.settle()
    for useragent, key in ((AGENT, session), (AGENT, None), (DESKTOP, None), ("claude-cli/2.1.358", None)):
        response, served = balancer.ask(useragent, session=key)
        assert refused(response, served), response.text
        assert "kept for its owner" in response.text and "Reset at" in response.text
        assert int(response.headers["retry-after"]) > 3600
    route = balancer.client.post("/api/anthropic/session-route", json={"sessionId": str(uuid4()), "model": OPUS})
    assert route.status_code == 429
    pool = balancer.client.get("/api/pools/headroom").json()["pools"]["anthropic"]
    assert pool["exhausted"] is True and pool["usable"] == 0
    assert balancer.ask(PROJECTS)[1] == RESERVE

    response, served = balancer.ask(AGENT, thread=resumed)
    assert response.status_code == 404 and "Replay the full conversation" in response.text and served is None
    assert balancer.ask(PROJECTS, thread=resumed)[1] == RESERVE

    balancer.read(REGULAR, 10)
    balancer.settle()
    assert balancer.ask(AGENT, session=session)[1] == REGULAR
    assert balancer.ask(PROJECTS)[1] == REGULAR


@pytest.mark.e2e
def test_short_window_stale_reading_and_fable_share_hold_the_floor(balancer):
    balancer.read(REGULAR, 100)
    balancer.read(RESERVE, 10, 80)
    response, served = balancer.ask(AGENT)
    assert refused(response, served), response.text
    assert balancer.ask(PROJECTS)[1] == RESERVE

    balancer.read(RESERVE, 10, 79)
    balancer.settle()
    response, served = balancer.ask(AGENT, model=FABLE)
    assert refused(response, served), response.text
    balancer.fable(RESERVE, 79)
    balancer.settle()
    assert balancer.ask(AGENT, model=FABLE)[1] == RESERVE
    balancer.fable(RESERVE, 80)
    balancer.settle()
    assert balancer.ask(AGENT)[1] == RESERVE
    response, served = balancer.ask(AGENT, model=FABLE)
    assert refused(response, served), response.text
    assert balancer.ask(PROJECTS, model=FABLE)[1] == RESERVE

    balancer.read(RESERVE, 10, age_minutes=45)
    balancer.settle()
    response, served = balancer.ask(AGENT)
    assert refused(response, served), response.text
    assert balancer.ask(PROJECTS)[1] == RESERVE


@pytest.mark.e2e
def test_a_briefly_full_regular_account_does_not_report_the_floor_reset(balancer):
    balancer.read(REGULAR, 10)
    balancer.read(RESERVE, 85)
    holder = threading.Thread(target=balancer.ask, args=(AGENT,), kwargs={"text": "hold this"})
    holder.start()
    for _ in range(100):
        if Upstream.served:
            break
        time.sleep(0.1)
    assert Upstream.served == [REGULAR]
    response, served = balancer.ask(AGENT)
    assert served is None and response.status_code in {429, 503}, response.text
    assert int(response.headers.get("retry-after", "0")) < 3600
    assert balancer.ask(PROJECTS)[1] == RESERVE
    Upstream.release.set()
    holder.join(timeout=20)
    assert balancer.ask(AGENT)[1] == REGULAR


@pytest.mark.e2e
def test_projects_keep_the_reserve_while_the_regular_account_cannot_serve(balancer):
    useragent = PROJECTS
    balancer.read(REGULAR, 10)
    balancer.read(RESERVE, 10)
    session = str(uuid4())
    holder = threading.Thread(target=balancer.ask, args=(AGENT,), kwargs={"text": "hold this"})
    holder.start()
    for _ in range(100):
        if Upstream.served:
            break
        time.sleep(0.1)
    assert Upstream.served == [REGULAR]
    for _ in range(3):
        response, served = balancer.ask(useragent, session=session)
        assert served == RESERVE, response.text
    started, served = balancer.ask(useragent, thread={"type": "create"})
    assert served == RESERVE
    resumed = {"type": "continue", "previous_message_id": started.json()["id"]}
    assert balancer.ask(useragent, thread=resumed)[1] == RESERVE
    Upstream.release.set()
    holder.join(timeout=20)

    balancer.limit(REGULAR, "rate_limited", 60)
    balancer.settle()
    assert balancer.ask(useragent, thread=resumed)[1] == RESERVE
    assert balancer.ask(useragent, session=session)[1] == RESERVE

    balancer.limit(REGULAR, "active", 0)
    balancer.settle()
    assert balancer.ask(useragent, session=session)[1] == REGULAR
    assert balancer.ask(useragent, thread=resumed)[1] == RESERVE


def _peer(account_id: str) -> Account:
    return Account(
        id=account_id,
        email=f"{account_id}@example.invalid",
        provider="anthropic",
        plan_type="claude",
        access_token_encrypted=b"x",
        refresh_token_encrypted=b"x",
        last_refresh=datetime.now(timezone.utc).replace(tzinfo=None),
        status=AccountStatus.ACTIVE,
    )


@pytest.mark.e2e
@pytest.mark.parametrize(("weekly", "sends"), [(79, True), (85, False)])
async def test_background_checks_leave_a_floored_account_alone(tmp_path, monkeypatch, app_instance, weekly, sends):
    account = _peer(RESERVE)
    monkeypatch.setenv("AGENT_LB_POOL_RESERVE_FLOORS", f"{RESERVE}=20")
    get_settings.cache_clear()
    now = datetime.now(timezone.utc)
    async with SessionLocal(expire_on_commit=False) as session:
        session.add(account)
        await session.commit()
        await UsageRepository(session).add_entry(
            RESERVE,
            weekly,
            window="secondary",
            reset_at=int((now + timedelta(days=4)).timestamp()),
            window_minutes=10080,
        )
    assert await kept_for_owner(account) is not sends
    attempts = AsyncMock()
    attempts.claim_continuous_attempt.return_value = None
    await WarmupDispatch(attempts)._enqueue_warmup_send(
        account=account,
        window=_ANTHROPIC_CONTINUOUS_WINDOW,
        reset_at=1,
        settings=Mock(),
        sender=Mock(),
        semaphore=asyncio.Semaphore(1),
        latest_attempts={},
    )
    assert attempts.claim_continuous_attempt.called is sends
    auto = PlannerSettings(mode="auto", allow_synthetic_traffic=True, dry_run=False, max_warmups_per_day=0)
    async with SessionLocal() as session:
        gate = QuotaWarmupService(session)._execution_gate
        _, reason = await gate(settings=auto, account=account, model=OPUS, force_probe=True)
    assert reason == ("daily_warmup_count_budget_exhausted" if sends else "reserve_floor")
    async with SessionLocal() as session:
        session.add(_peer(REGULAR))
        await session.commit()
    assert await kept_for_owner(account)
    account.status = AccountStatus.REAUTH_REQUIRED
    assert not await kept_for_owner(account)
    get_settings.cache_clear()
