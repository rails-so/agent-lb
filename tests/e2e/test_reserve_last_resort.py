from __future__ import annotations

import json
import os
import resource
import time
from uuid import uuid4

import pytest
from sqlalchemy import update

from app.core.config.settings import get_settings
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import SessionLocal
from app.modules.federation.repository import FederationRepository
from app.modules.proxy.last_resort import held_reserves
from app.modules.proxy.out_of_use import (
    SINCE_FILE,
    WITHHELD_FILE,
    out_of_use_since,
    record_out_of_use,
    record_withheld_providers,
)
from tests.e2e.reserve_support import (
    AGENT,
    OPUS,
    REGULAR,
    RESERVE,
    Upstream,
    balancer_service,
    claude_account,
    refused,
)

__all__ = ["balancer_service"]


def _sign_out(balancer, account: str, status: str = "reauth_required") -> None:
    balancer.db.execute("UPDATE accounts SET status = ? WHERE id = ?", (status, account))


def _agent_gets_the_reserve(balancer, *, regular_may_serve: bool = False) -> bool:
    balancer.settle()
    before = len(Upstream.served)
    response, served = balancer.ask(AGENT)
    if RESERVE in Upstream.served[before:]:
        return True
    if served is None:
        assert response.status_code in {429, 503}, response.text
    else:
        assert regular_may_serve and served == REGULAR, response.text
    return False


@pytest.mark.e2e
def test_a_busy_or_unread_account_does_not_open_the_reserve(balancer):
    balancer.db.execute("UPDATE accounts SET created_at = '2026-01-01 00:00:00'")
    balancer.read(RESERVE, 5)
    balancer.read(REGULAR, 95, 100)
    assert not _agent_gets_the_reserve(balancer, regular_may_serve=True), "a spent short window is not an empty week"

    balancer.read(REGULAR, 99.5)
    balancer.limit(REGULAR, "rate_limited", 60)
    assert not _agent_gets_the_reserve(balancer), "a rate limit is not an empty week"
    balancer.limit(REGULAR, "quota_exceeded", 60)
    assert not _agent_gets_the_reserve(balancer), "a quota pause is not an empty week"

    balancer.limit(REGULAR, "active", 0)
    balancer.read(REGULAR, 100, age_minutes=45)
    assert not _agent_gets_the_reserve(balancer, regular_may_serve=True), "an old reading is not an empty week"
    _sign_out(balancer, REGULAR)
    balancer.read(REGULAR, 100, age_minutes=120)
    assert not _agent_gets_the_reserve(balancer), "a fresh lapse must not open the reserve"
    balancer.db.execute("DELETE FROM usage_history WHERE account_id = ?", (REGULAR,))
    assert not _agent_gets_the_reserve(balancer), "a missing reading must not open the reserve"


@pytest.mark.e2e
def test_accounts_out_of_use_stop_holding_the_reserve_after_a_day(balancer):
    balancer.read(RESERVE, 5)
    balancer.read(REGULAR, 40, age_minutes=10 * 24 * 60)
    balancer.db.execute("UPDATE accounts SET created_at = '2026-01-01 00:00:00'")

    assert (balancer.home / "out-of-use.json").exists(), "the running proxy keeps the record itself"
    _sign_out(balancer, REGULAR)
    assert not _agent_gets_the_reserve(balancer), "a lapse of unknown age must not open the reserve"
    balancer.out_of_use(2)
    assert not _agent_gets_the_reserve(balancer), "a two-hour lapse must not open the reserve"
    balancer.out_of_use(25)
    assert _agent_gets_the_reserve(balancer), "signed out for over a day"

    _sign_out(balancer, REGULAR, "active")
    balancer.db.execute(
        "UPDATE accounts SET owner_instance = 'gone', access_expires_at = '2026-01-02 00:00:00' WHERE id = ?",
        (REGULAR,),
    )
    balancer.out_of_use(2)
    assert not _agent_gets_the_reserve(balancer), "a mirrored token that ran out two hours ago"
    balancer.out_of_use(25)
    assert _agent_gets_the_reserve(balancer), "a mirrored token that ran out over a day ago"


@pytest.mark.e2e
def test_unpaid_and_paused_accounts_do_not_hold_the_reserve_for_ever(balancer):
    balancer.read(RESERVE, 5)
    balancer.read(REGULAR, 40)
    _sign_out(balancer, REGULAR, "paused")
    assert _agent_gets_the_reserve(balancer), "an account a person paused"

    _sign_out(balancer, REGULAR, "active")
    balancer.db.execute("UPDATE accounts SET subscription_status = 'canceled' WHERE id = ?", (REGULAR,))
    balancer.out_of_use(2)
    assert not _agent_gets_the_reserve(balancer), "unpaid for two hours"
    balancer.out_of_use(25)
    assert _agent_gets_the_reserve(balancer), "unpaid for over a day, with fresh readings"

    balancer.db.execute("UPDATE accounts SET subscription_status = 'active' WHERE id = ?", (REGULAR,))
    assert not _agent_gets_the_reserve(balancer, regular_may_serve=True), "paid again"


@pytest.mark.e2e
def test_the_reserve_opens_at_empty_and_closes_at_its_floor(balancer):
    balancer.read(RESERVE, 5)
    balancer.read(REGULAR, 100, age_minutes=45)
    response, served = balancer.ask(AGENT)
    assert refused(response, served), response.text
    assert int(response.headers["retry-after"]) <= 60, "the next reading may open it"

    balancer.read(REGULAR, 100)
    assert _agent_gets_the_reserve(balancer), "every other week is empty"
    balancer.db.execute("UPDATE usage_history SET reset_at = ? WHERE account_id = ?", (int(time.time()) - 5, REGULAR))
    assert not _agent_gets_the_reserve(balancer, regular_may_serve=True), "a week that has started over is not empty"
    balancer.read(REGULAR, 100)
    balancer.read(RESERVE, 80)
    assert not _agent_gets_the_reserve(balancer), "the floor stays below the rule"


@pytest.mark.e2e
async def test_time_out_of_use_starts_when_it_is_first_seen(tmp_path, monkeypatch, app_instance):
    monkeypatch.setenv("AGENT_LB_POOL_RESERVE_FLOORS", f"{RESERVE}=20")
    monkeypatch.setenv("AGENT_LB_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    async with SessionLocal() as session:
        session.add(claude_account(REGULAR))
        await session.commit()

    async def status(value: AccountStatus) -> dict[str, float]:
        async with SessionLocal() as session:
            await session.execute(update(Account).where(Account.id == REGULAR).values(status=value))
            await session.commit()
        await record_out_of_use()
        return dict(out_of_use_since())

    assert await status(AccountStatus.ACTIVE) == {}
    first = await status(AccountStatus.REAUTH_REQUIRED)
    assert time.time() - first[REGULAR] < 10
    assert await status(AccountStatus.DEACTIVATED) == first
    assert await status(AccountStatus.PAUSED) == {}
    second = await status(AccountStatus.REAUTH_REQUIRED)
    assert second[REGULAR] > first[REGULAR]
    unwatched = time.time() - 7200
    os.utime(tmp_path / SINCE_FILE, (unwatched, unwatched))
    assert (await status(AccountStatus.REAUTH_REQUIRED))[REGULAR] > second[REGULAR]
    for broken in ("{cut o", '{"seat-regular": NaN}', '{"seat-regular": 1' + "0" * 400 + "}", "[1]"):
        (tmp_path / SINCE_FILE).write_text(broken)
        assert dict(out_of_use_since()) == {}, broken
    assert time.time() - (await status(AccountStatus.REAUTH_REQUIRED))[REGULAR] < 10
    get_settings.cache_clear()


def _weekly(account_id: str, used: float) -> UsageHistory:
    now = utcnow()
    return UsageHistory(
        account_id=account_id,
        provider="anthropic",
        window="secondary",
        used_percent=used,
        recorded_at=now,
        reset_at=naive_utc_to_epoch(now) + 86400,
        window_minutes=10080,
    )


@pytest.mark.e2e
def test_a_standby_opens_the_reserve_only_when_the_main_proxy_withholds_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_LB_POOL_RESERVE_FLOORS", f"{RESERVE}=20")
    monkeypatch.setenv("AGENT_LB_DATA_DIR", str(tmp_path))
    accounts = [claude_account(REGULAR), claude_account(RESERVE)]

    def held() -> bool:
        return RESERVE in held_reserves(accounts, {REGULAR: _weekly(REGULAR, 100)})

    get_settings.cache_clear()
    assert not held(), "the main proxy itself has nobody to ask"
    monkeypatch.setenv("AGENT_LB_FEDERATION_PEER_URL", "http://127.0.0.1:9")
    get_settings.cache_clear()
    assert held(), "never heard from the main proxy"
    record_withheld_providers(None)
    assert held(), "an older main proxy does not say"
    record_withheld_providers({"anthropic"})
    assert held()
    record_withheld_providers({"openai"})
    assert not held()
    old = time.time() - 2000
    os.utime(tmp_path / WITHHELD_FILE, (old, old))
    assert held(), "the main proxy has been silent for over 30 minutes"
    for broken in ("[cut o", '[["a"]]', "{}"):
        (tmp_path / WITHHELD_FILE).write_text(broken)
        assert held(), broken
    record_withheld_providers({"openai"})
    assert not held()
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (3, limits[1]))
    try:
        record_withheld_providers({"anthropic"})
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert held(), "a word that could not be stored must not leave the old one standing"
    assert not list(tmp_path.glob("*.json.*"))
    get_settings.cache_clear()


@pytest.mark.e2e
async def test_the_main_proxy_judges_the_accounts_it_does_not_send(tmp_path, monkeypatch, app_instance):
    monkeypatch.setenv("AGENT_LB_POOL_RESERVE_FLOORS", f"{RESERVE}=20")
    monkeypatch.setenv("AGENT_LB_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    async with SessionLocal() as session:
        unsent, reserve = claude_account(REGULAR), claude_account(RESERVE)
        session.add_all([unsent, reserve])
        await session.flush()
        repo = FederationRepository(session)

        async def withheld(sent: set[str]) -> set[str]:
            return await repo.withheld_providers([unsent, reserve], sent)

        assert await withheld({REGULAR}) == set(), "the reserve itself never counts"
        assert await withheld({RESERVE}) == {"anthropic"}, "no reading yet"
        session.add(_weekly(REGULAR, 100))
        await session.flush()
        assert await withheld({RESERVE}) == set(), "its week is empty"
        unsent.status = AccountStatus.REAUTH_REQUIRED
        assert await withheld({RESERVE}) == {"anthropic"}, "a fresh lapse"
        (tmp_path / SINCE_FILE).write_text(json.dumps({REGULAR: time.time() - 25 * 3600}))
        assert await withheld({RESERVE}) == set(), "out of use for over a day"
    get_settings.cache_clear()


@pytest.mark.e2e
def test_no_other_way_leads_to_a_held_reserve(balancer):
    session = str(uuid4())
    balancer.read(REGULAR, 100)
    balancer.read(RESERVE, 5)
    assert balancer.ask(AGENT, session=session)[1] == RESERVE
    started, served = balancer.ask(AGENT, session=session, thread={"type": "create"})
    assert served == RESERVE
    resumed = {"type": "continue", "previous_message_id": started.json()["id"]}

    balancer.read(REGULAR, 95)
    balancer.limit(REGULAR, "rate_limited", 60)
    balancer.settle()
    before = len(Upstream.served)
    assert balancer.ask(AGENT, session=session)[1] is None
    response, served = balancer.ask(AGENT, thread=resumed)
    assert response.status_code == 404 and served is None
    counted = balancer.client.post(
        "/v1/messages/count_tokens",
        headers={"user-agent": AGENT},
        json={"model": OPUS, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert not counted.is_success
    route = balancer.client.post("/api/anthropic/session-route", json={"sessionId": str(uuid4()), "model": OPUS})
    assert not route.is_success
    assert Upstream.served[before:] == []

    balancer.read(REGULAR, 10)
    balancer.limit(REGULAR, "active", 0)
    Upstream.refusing.add(REGULAR)
    balancer.settle()
    before = len(Upstream.served)
    for _ in range(4):
        response, _ = balancer.ask(AGENT)
        assert not response.is_success, response.text
    assert set(Upstream.served[before:]) == {REGULAR}


@pytest.mark.e2e
def test_one_empty_week_does_not_speak_for_the_others(balancer):
    balancer.db.execute(
        "INSERT INTO accounts (id, email, provider, plan_type, access_token_encrypted, refresh_token_encrypted,"
        " last_refresh, status, access_expires_at) SELECT 'seat-second', 'second@example.invalid', provider,"
        " plan_type, access_token_encrypted, refresh_token_encrypted, last_refresh, 'rate_limited',"
        " access_expires_at FROM accounts WHERE id = ?",
        (REGULAR,),
    )
    balancer.limit("seat-second", "rate_limited", 60)
    balancer.read(REGULAR, 100)
    balancer.read("seat-second", 60)
    balancer.read(RESERVE, 5)
    response, served = balancer.ask(AGENT)
    assert refused(response, served), response.text
    balancer.read("seat-second", 100)
    balancer.settle()
    assert balancer.ask(AGENT)[1] == RESERVE
