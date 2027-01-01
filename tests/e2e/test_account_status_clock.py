from __future__ import annotations

import time

import pytest

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.quota_models import QuotaPlannerSettings
from app.db.session import SessionLocal
from app.modules.limit_warmup.policy import _primary_window_is_cold

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


@pytest.fixture
def machine_zone(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    with monkeypatch.context() as patch:
        patch.setenv("TZ", request.param)
        time.tzset()
        yield
    time.tzset()


_ZONES = pytest.mark.parametrize("machine_zone", ["America/New_York", "Europe/Berlin"], indirect=True)
_RESETS = pytest.mark.parametrize("reset_in", [1800, -1800], ids=["reset-ahead", "reset-passed"])


async def _add_account(status: AccountStatus, plan: str, reset_at: int, window_reset_at: int) -> None:
    token = TokenEncryptor().encrypt("unused")
    async with SessionLocal() as db:
        db.add(
            Account(
                id="clock",
                email="clock@example.com",
                plan_type=plan,
                access_token_encrypted=token,
                refresh_token_encrypted=token,
                id_token_encrypted=token,
                last_refresh=utcnow(),
                status=status,
                reset_at=reset_at,
            )
        )
        await db.flush()
        for window, minutes in (("primary", 300), ("secondary", 10080)):
            db.add(
                UsageHistory(
                    account_id="clock",
                    window=window,
                    window_minutes=minutes,
                    used_percent=20.0,
                    reset_at=window_reset_at,
                    recorded_at=utcnow(),
                )
            )
        await db.commit()


@_ZONES
@_RESETS
@pytest.mark.parametrize("plan", ["plus", "free"])
@pytest.mark.parametrize("status", [AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED])
async def test_a_blocked_account_returns_when_its_reset_passes(client, machine_zone, reset_in, plan, status):
    reset_at = int(time.time()) + reset_in
    await _add_account(status, plan, reset_at, reset_at + 86400)
    response = await client.get("/api/accounts")
    assert response.status_code == 200
    shown = [account["status"] for account in response.json()["accounts"]]
    assert shown == [status.value if reset_in > 0 else "active"]


@_ZONES
@_RESETS
async def test_the_planner_leaves_an_open_window_alone(client, machine_zone, reset_in):
    await _add_account(AccountStatus.ACTIVE, "plus", 0, int(time.time()) + reset_in)
    async with SessionLocal() as db:
        db.add(
            QuotaPlannerSettings(id=1, mode="auto", dry_run=False, allow_synthetic_traffic=True, max_warmups_per_day=0)
        )
        await db.commit()
    response = await client.post("/api/quota-planner/warm-now", json={"accountId": "clock", "forceProbe": True})
    assert response.status_code == 200, response.text
    reason = "account_window_already_active" if reset_in > 0 else "daily_warmup_count_budget_exhausted"
    assert reason in response.text


@_ZONES
@_RESETS
async def test_a_warmup_needs_a_window_that_has_ended(machine_zone, reset_in):
    window = UsageHistory(reset_at=int(time.time()) + reset_in)
    assert _primary_window_is_cold(Account(), window, utcnow()) is (reset_in < 0)
