from __future__ import annotations

import time

import pytest

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import SessionLocal

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


@pytest.fixture
def machine_zone(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    with monkeypatch.context() as patch:
        patch.setenv("TZ", request.param)
        time.tzset()
        yield
    time.tzset()


@pytest.mark.parametrize(
    ("machine_zone", "reset_in_seconds", "expected"),
    [
        ("America/New_York", 1800, "quota_exceeded"),
        ("America/New_York", -1800, "active"),
        ("Europe/Berlin", 1800, "quota_exceeded"),
        ("Europe/Berlin", -1800, "active"),
    ],
    indirect=["machine_zone"],
)
async def test_a_used_up_account_returns_when_its_reset_passes(client, machine_zone, reset_in_seconds, expected):
    token = TokenEncryptor().encrypt("unused")
    reset_at = int(time.time()) + reset_in_seconds
    async with SessionLocal() as db:
        db.add(
            Account(
                id="clock",
                email="clock@example.com",
                plan_type="plus",
                access_token_encrypted=token,
                refresh_token_encrypted=token,
                id_token_encrypted=token,
                last_refresh=utcnow(),
                status=AccountStatus.QUOTA_EXCEEDED,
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
                    reset_at=reset_at + 86400,
                    recorded_at=utcnow(),
                )
            )
        await db.commit()
    response = await client.get("/api/accounts")
    assert response.status_code == 200
    assert [account["status"] for account in response.json()["accounts"]] == [expected]
