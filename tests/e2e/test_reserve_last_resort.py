from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from tests.e2e.reserve_support import (
    AGENT,
    OPUS,
    REGULAR,
    RESERVE,
    Upstream,
    balancer_service,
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
def test_agents_reach_the_reserve_once_no_account_in_use_has_week_left(balancer):
    balancer.read(RESERVE, 5)
    _sign_out(balancer, REGULAR)
    balancer.read(REGULAR, 40, age_minutes=25 * 60)
    assert _agent_gets_the_reserve(balancer), "an account signed out for over a day must not hold the reserve"
    _sign_out(balancer, REGULAR, "active")

    _sign_out(balancer, REGULAR, "paused")
    balancer.read(REGULAR, 40)
    assert _agent_gets_the_reserve(balancer), "an account a person paused must not hold the reserve"

    _sign_out(balancer, REGULAR, "active")
    for hours, opens in ((2, False), (25, True)):
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).replace(tzinfo=None).isoformat(" ")
        balancer.db.execute(
            "UPDATE accounts SET subscription_status = 'canceled', subscription_last_verified_at = ? WHERE id = ?",
            (since, REGULAR),
        )
        assert _agent_gets_the_reserve(balancer) is opens, f"unpaid for {hours} hours"

    balancer.db.execute("UPDATE accounts SET subscription_status = 'active' WHERE id = ?", (REGULAR,))
    balancer.read(REGULAR, 100)
    assert _agent_gets_the_reserve(balancer), "every other week is empty"
    balancer.read(RESERVE, 80)
    assert not _agent_gets_the_reserve(balancer), "the floor stays below the rule"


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
