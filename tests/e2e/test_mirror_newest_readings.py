from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import SessionLocal
from app.modules.federation.mirror_quota import load_mirror_quota_snapshots

NOW = datetime(2026, 12, 29, 11, 0)


def _reading(account: str, window: str | None, used: float, minutes_ago: int) -> UsageHistory:
    return UsageHistory(
        account_id=account,
        provider="anthropic",
        window=window,
        used_percent=used,
        recorded_at=NOW - timedelta(minutes=minutes_ago),
    )


@pytest.mark.e2e
async def test_mirror_sends_the_newest_reading_of_every_window(app_instance):
    async with SessionLocal() as session:
        for name in ("one", "two", "empty", "not-asked"):
            session.add(
                Account(
                    id=name,
                    email=f"{name}@example.invalid",
                    provider="anthropic",
                    plan_type="claude",
                    access_token_encrypted=b"x",
                    refresh_token_encrypted=b"x",
                    last_refresh=NOW,
                    status=AccountStatus.ACTIVE,
                )
            )
        await session.flush()
        for window, base in (("primary", 10), ("secondary", 20), ("monthly", 30), ("credits", 40)):
            session.add_all([_reading("one", window, base, 60), _reading("one", window, base + 1, 1)])
        session.add_all(
            [_reading("one", None, 99, 0), _reading("two", "primary", 5, 2), _reading("two", "primary", 6, 2)]
        )
        session.add(_reading("not-asked", "primary", 77, 1))
        await session.flush()
        session.add(_reading("one", "secondary", 50, 30))
        await session.commit()

        statements: list[str] = []
        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
        usage, _ = await load_mirror_quota_snapshots(session, ["one", "two", "empty"])

    assert {row.window: row.used_percent for row in usage["one"]} == {
        "primary": 11,
        "secondary": 21,
        "monthly": 31,
        "credits": 41,
    }
    assert [(row.window, row.used_percent) for row in usage["two"]] == [("primary", 6)]
    assert usage.keys() == {"one", "two"}
    readings = [statement for statement in statements if "FROM usage_history" in statement]
    assert len(readings) == 1 and "max(" not in readings[0] and "GROUP BY" not in readings[0]
