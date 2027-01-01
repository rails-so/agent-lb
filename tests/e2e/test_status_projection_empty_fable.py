from __future__ import annotations

import pytest

from app.status_projection import _project_account


@pytest.mark.e2e
def test_project_account_handles_empty_fable_scoped_weekly_dict() -> None:
    projected = _project_account(
        {
            "accountId": "acct-1",
            "provider": "anthropic",
            "email": "user@example.invalid",
            "status": "active",
            "fableEligible": True,
            "fableScopedWeekly": {},
        }
    )
    assert projected["fable"] == {
        "routing_policy_eligible": True,
        "scoped_weekly": {"remaining_percent": None, "reset_at": None},
        "freshness": "unknown",
        "recorded_at": None,
    }
