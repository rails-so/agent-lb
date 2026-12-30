from __future__ import annotations

from datetime import datetime, timezone

from app.pool_reset_rule import decide

NOW = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
STAMP = "2026-12-30T19:58:00Z"


def seat(name: str, **changes) -> dict:
    return {
        "account": name,
        "status": "active",
        "reserved": False,
        "usable_now": True,
        "weekly_all_points_left": 5.0,
        "weekly_all_points_last_1h": 4.0,
        "weekly_all_used_pct": 96.0,
        "fable_weekly_used_pct": 90.0,
        "resets_held": 1,
        "limits_recorded_at": STAMP,
    } | changes


def judge(*seats: dict) -> dict:
    return decide(
        {"generated_at": STAMP, "accounts_now": list(seats)},
        now=NOW,
        owned={entry["account"] for entry in seats},
        redemptions=[],
        held=False,
        lanes={"lanes": ["lane"], "why": ""},
    )


def test_reserved_and_paused_accounts_are_neither_counted_nor_reset():
    found = judge(
        seat("plain"),
        seat("owner", reserved=True, weekly_all_points_left=75.0, fable_weekly_used_pct=100.0),
        seat("paused", status="paused", usable_now=False, weekly_all_points_left=60.0),
    )
    assert found["action"] == "redeem"
    assert [entry["account"] for entry in found["candidates"]] == ["plain"]
    assert found["counted_accounts"] == ["plain"]
    assert (found["points_left"], found["usable_points"], found["banked_total"]) == (5.0, 5.0, 1)
    assert set(found["skipped"]) == {"owner: kept for its owner", "paused: status paused"}


def test_nothing_is_reset_when_only_the_reserved_account_has_a_reset():
    found = judge(seat("plain", resets_held=0), seat("owner", reserved=True))
    assert found["action"] == "no_candidate"
    assert found["candidates"] == []


def test_a_reset_account_in_ordinary_use_still_counts():
    found = judge(seat("plain", weekly_all_points_left=80.0, weekly_all_used_pct=20.0))
    assert found["action"] == "wait"
    assert found["counted_accounts"] == ["plain"]
