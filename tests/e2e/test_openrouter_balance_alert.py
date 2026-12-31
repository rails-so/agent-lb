from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.e2e.openrouter_balance_support import OpenRouterHarness, wait_for


@pytest.fixture(name="harness")
def openrouter_harness(tmp_path: Path):
    item = OpenRouterHarness(tmp_path)
    try:
        yield item
    finally:
        item.close()


@pytest.mark.e2e
def test_stale_balance_refreshes_and_skips_paused_and_deactivated(harness: OpenRouterHarness) -> None:
    active_key = "fake-openrouter-key-active"
    paused_key = "fake-openrouter-key-paused"
    deactivated_key = "fake-openrouter-key-deactivated"
    harness.credits.set_balance(active_key, cap=50.0, spent=35.5)
    harness.credits.set_balance(paused_key, cap=50.0, spent=45.0)
    harness.credits.set_balance(deactivated_key, cap=50.0, spent=45.0)

    with harness.run_server() as client:
        active_id = harness.import_openrouter(
            client, api_key=active_key, alias="Active Wallet", email="active@example.invalid"
        )
        paused_id = harness.import_openrouter(
            client, api_key=paused_key, alias="Paused Wallet", email="paused@example.invalid"
        )
        dead_id = harness.import_openrouter(
            client, api_key=deactivated_key, alias="Dead Wallet", email="dead@example.invalid"
        )
        with harness.db() as conn:
            conn.execute("UPDATE accounts SET status = 'paused' WHERE id = ?", (paused_id,))
            conn.execute("UPDATE accounts SET status = 'deactivated' WHERE id = ?", (dead_id,))
        harness.wait_polls(active_key, 2)
        harness.credits.clear_requests()

        def _active_refreshed() -> bool:
            accounts = {row["accountId"]: row for row in client.get("/api/accounts").json()["accounts"]}
            return accounts[active_id]["creditsBalance"] == pytest.approx(14.5)

        wait_for(_active_refreshed, timeout=8.0, message="stale balance was not refreshed")
        harness.wait_polls(active_key, 2)
        assert harness.credits.count(paused_key) == 0
        assert harness.credits.count(deactivated_key) == 0

        with harness.db() as conn:
            row = conn.execute(
                "SELECT provider, window, used_percent, credits_has, credits_unlimited, credits_balance, credits_cap, credits_spent "
                "FROM usage_history WHERE account_id = ? AND window = 'credits' ORDER BY id DESC LIMIT 1",
                (active_id,),
            ).fetchone()
        assert row == ("openrouter", "credits", 0.0, 1, 0, 14.5, 50.0, 35.5)

        harness.credits.set_balance(active_key, cap=50.0, spent=50.0)

        def _exhausted_reflected() -> bool:
            accounts = {row["accountId"]: row for row in client.get("/api/accounts").json()["accounts"]}
            return (
                accounts[active_id]["creditsBalance"] == pytest.approx(0.0)
                and accounts[active_id]["status"] == "quota_exceeded"
            )

        wait_for(_exhausted_reflected, timeout=8.0, message="exhausted balance did not update eligibility")


@pytest.mark.e2e
def test_threshold_warnings_fire_once_route_critical_target_and_survive_restart(harness: OpenRouterHarness) -> None:
    key = "fake-openrouter-key-thresholds"
    email = "private-wallet-address@example.invalid"
    harness.credits.set_balance(key, cap=50.0, spent=25.0)
    extra_env = {
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_TARGET": "ops-thread",
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_CRITICAL_TARGET": "urgent-thread",
    }

    with harness.run_server(extra_env=extra_env) as client:
        account_id = harness.import_openrouter(client, api_key=key, alias="Main Wallet", email=email)
        harness.wait_polls(key, 2)
        assert harness.t3.delivered() == []

        harness.credits.set_balance(key, cap=50.0, spent=41.0)
        wait_for(lambda: len(harness.t3.delivered()) == 1, timeout=8.0, message="low warning not delivered")
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 1
        assert harness.t3.delivered()[0]["target"] == "ops-thread"
        assert "Main Wallet" in str(harness.t3.delivered()[0]["message"])

    harness.credits.set_balance(key, cap=50.0, spent=41.5)
    with harness.run_server(extra_env=extra_env) as client:
        del client
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 1

        harness.credits.set_balance(key, cap=50.0, spent=48.5)
        wait_for(
            lambda: len(harness.t3.delivered()) == 3,
            timeout=8.0,
            message="critical warning not delivered to both targets",
        )
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 3
        assert {item["target"] for item in harness.t3.delivered()[1:3]} == {"ops-thread", "urgent-thread"}

        harness.credits.set_balance(key, cap=50.0, spent=50.0)
        wait_for(
            lambda: len(harness.t3.delivered()) == 5,
            timeout=8.0,
            message="exhausted warning not delivered to both targets",
        )
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 5
        assert {item["target"] for item in harness.t3.delivered()[3:5]} == {"ops-thread", "urgent-thread"}

    combined_messages = "\n".join(str(item["message"]) for item in harness.t3.delivered())
    server_logs = harness.log_path.read_text(encoding="utf-8")
    alert_log_lines = "\n".join(line for line in server_logs.splitlines() if "openrouter_balance" in line.lower())
    for secret in (key, email, account_id):
        assert secret not in combined_messages
        assert secret not in alert_log_lines
    for secret in (key, email):
        assert secret not in server_logs


@pytest.mark.e2e
def test_failed_delivery_is_retried_including_partial_critical_failure(harness: OpenRouterHarness) -> None:
    key = "fake-openrouter-key-retry"
    harness.credits.set_balance(key, cap=50.0, spent=42.0)
    harness.t3.set_failing(["ops-thread"])
    extra_env = {
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_TARGET": "ops-thread",
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_CRITICAL_TARGET": "urgent-thread",
    }

    with harness.run_server(extra_env=extra_env) as client:
        harness.import_openrouter(client, api_key=key, alias="Retry Wallet", email="retry@example.invalid")
        wait_for(
            lambda: any(item["failed"] and item["target"] == "ops-thread" for item in harness.t3.attempts()),
            timeout=8.0,
            message="expected failed delivery attempt",
        )
        assert harness.t3.delivered() == []

        harness.t3.set_failing([])
        wait_for(lambda: len(harness.t3.delivered()) == 1, timeout=8.0, message="low warning retry did not deliver")
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 1

        harness.t3.set_failing(["urgent-thread"])
        harness.credits.set_balance(key, cap=50.0, spent=48.5)
        wait_for(
            lambda: (
                len(harness.t3.delivered()) == 2
                and any(item["failed"] and item["target"] == "urgent-thread" for item in harness.t3.attempts())
            ),
            timeout=8.0,
            message="expected ops-thread success and urgent-thread failure",
        )
        harness.t3.set_failing([])
        wait_for(lambda: len(harness.t3.delivered()) == 3, timeout=8.0, message="urgent-thread retry did not deliver")
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 3
        assert [item["target"] for item in harness.t3.delivered()] == ["ops-thread", "ops-thread", "urgent-thread"]


@pytest.mark.e2e
def test_two_consecutive_failures_warn_without_changing_account_status(harness: OpenRouterHarness) -> None:
    key = "fake-openrouter-key-failures"
    harness.credits.set_balance(key, cap=50.0, spent=25.0)
    extra_env = {
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_TARGET": "ops-thread",
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_CRITICAL_TARGET": "urgent-thread",
    }

    with harness.run_server(extra_env=extra_env) as client:
        account_id = harness.import_openrouter(client, api_key=key, alias="Flaky Wallet", email="flaky@example.invalid")
        harness.wait_polls(key, 1)

        harness.credits.gate = threading.Event()
        harness.credits.set_status(key, 502)
        before = harness.credits.count(key)
        harness.credits.gate.set()
        wait_for(lambda: harness.credits.count(key) >= before + 1, timeout=8.0)
        harness.credits.gate.clear()
        time.sleep(0.25)
        assert harness.t3.delivered() == []
        with harness.db() as conn:
            assert conn.execute("SELECT status FROM accounts WHERE id = ?", (account_id,)).fetchone() == ("active",)

        harness.credits.set_balance(key, cap=float("nan"), spent=25.0)
        harness.credits.gate.set()
        wait_for(lambda: len(harness.t3.delivered()) == 1, timeout=8.0, message="two consecutive failures did not warn")
        assert harness.t3.delivered()[0]["target"] == "ops-thread"
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 1
        with harness.db() as conn:
            assert conn.execute("SELECT status FROM accounts WHERE id = ?", (account_id,)).fetchone() == ("active",)

        harness.credits.set_balance(key, cap=50.0, spent=25.0)
        wait_for(lambda: len(harness.t3.delivered()) == 2, timeout=8.0, message="recovery after failures did not fire")
        assert harness.t3.delivered()[1]["target"] == "ops-thread"
        assert "recovered" in str(harness.t3.delivered()[1]["message"]).lower()
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 2


@pytest.mark.e2e
def test_recovery_sends_one_line_and_rearms_thresholds(harness: OpenRouterHarness) -> None:
    key = "fake-openrouter-key-recovery"
    harness.credits.set_balance(key, cap=50.0, spent=42.0)
    extra_env = {
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_TARGET": "ops-thread",
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_CRITICAL_TARGET": "urgent-thread",
    }

    with harness.run_server(extra_env=extra_env) as client:
        harness.import_openrouter(client, api_key=key, alias="Refill Wallet", email="refill@example.invalid")
        wait_for(lambda: len(harness.t3.delivered()) == 1, timeout=8.0, message="initial low warning not sent")

        harness.credits.set_balance(key, cap=100.0, spent=42.0)
        wait_for(lambda: len(harness.t3.delivered()) == 2, timeout=8.0, message="recovery line not sent")
        assert harness.t3.delivered()[1]["target"] == "ops-thread"
        assert "recovered" in str(harness.t3.delivered()[1]["message"]).lower()
        assert "\n" not in str(harness.t3.delivered()[1]["message"])
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 2

        harness.credits.set_balance(key, cap=100.0, spent=92.0)
        wait_for(lambda: len(harness.t3.delivered()) == 3, timeout=8.0, message="re-armed low warning not sent")
        assert harness.t3.delivered()[2]["target"] == "ops-thread"


@pytest.mark.e2e
def test_pace_warning_within_24h_and_topup_never_breaks_pace(harness: OpenRouterHarness) -> None:
    key = "fake-openrouter-key-pace"
    harness.credits.set_balance(key, cap=60.0, spent=28.0)
    extra_env = {
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_TARGET": "ops-thread",
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_CRITICAL_TARGET": "urgent-thread",
    }

    with harness.run_server(extra_env=extra_env) as client:
        account_id = harness.import_openrouter(
            client,
            api_key=key,
            alias="Fast Burn",
            email="pace@example.invalid",
            credits_balance=26.0,
            credits_cap=50.0,
            credits_spent=24.0,
        )
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with harness.db() as conn:
            conn.execute("DELETE FROM usage_history WHERE account_id = ? AND window = 'credits'", (account_id,))
            conn.execute(
                "INSERT INTO usage_history (account_id, provider, recorded_at, window, used_percent, credits_has, credits_unlimited, credits_balance, credits_cap, credits_spent) "
                "VALUES (?, 'openrouter', ?, 'credits', 0.0, 1, 0, ?, ?, ?)",
                (account_id, (now - timedelta(hours=2)).isoformat(" "), 26.0, 50.0, 24.0),
            )
            conn.execute(
                "INSERT INTO usage_history (account_id, provider, recorded_at, window, used_percent, credits_has, credits_unlimited, credits_balance, credits_cap, credits_spent) "
                "VALUES (?, 'openrouter', ?, 'credits', 0.0, 1, 0, ?, ?, ?)",
                (account_id, (now - timedelta(hours=1)).isoformat(" "), 34.0, 60.0, 26.0),
            )

        wait_for(
            lambda: len(harness.t3.delivered()) == 1, timeout=8.0, message="24h pace warning not sent after top-up"
        )
        assert harness.t3.delivered()[0]["target"] == "ops-thread"
        assert "Fast Burn" in str(harness.t3.delivered()[0]["message"])
        assert "run out" in str(harness.t3.delivered()[0]["message"]).lower()
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 1

        harness.credits.set_balance(key, cap=80.0, spent=28.0)
        harness.wait_polls(key, 3)
        assert len(harness.t3.delivered()) == 1

        harness.credits.set_balance(key, cap=200.0, spent=28.5)
        wait_for(
            lambda: len(harness.t3.delivered()) == 2,
            timeout=8.0,
            message="pace recovery line not sent after large top-up",
        )
        assert harness.t3.delivered()[1]["target"] == "ops-thread"
        assert "recovered" in str(harness.t3.delivered()[1]["message"]).lower()
        harness.wait_polls(key, 2)
        assert len(harness.t3.delivered()) == 2


@pytest.mark.e2e
def test_off_by_default_and_mirror_send_nothing(harness: OpenRouterHarness) -> None:
    key = "fake-openrouter-key-disabled"
    harness.credits.set_balance(key, cap=50.0, spent=50.0)
    extra_env = {
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_TARGET": "ops-thread",
        "AGENT_LB_OPENROUTER_BALANCE_ALERT_CRITICAL_TARGET": "urgent-thread",
    }

    with harness.run_server(extra_env=extra_env, enabled=None) as client:
        harness.import_openrouter(
            client,
            api_key=key,
            alias="Quiet Wallet",
            email="quiet@example.invalid",
            credits_balance=50.0,
            credits_cap=50.0,
            credits_spent=0.0,
        )
        time.sleep(0.4)
        assert harness.credits.count(key) == 0
        assert harness.t3.delivered() == []

    mirror_env = {**extra_env, "AGENT_LB_FEDERATION_PEER_URL": "http://127.0.0.1:9"}
    with harness.run_server(extra_env=mirror_env, enabled=True) as client:
        del client
        time.sleep(0.4)
        assert harness.credits.count(key) == 0
        assert harness.t3.delivered() == []

    with harness.run_server(extra_env=extra_env, enabled=True) as client:
        del client
        wait_for(
            lambda: len(harness.t3.delivered()) == 2, timeout=8.0, message="enabled non-mirror server did not alert"
        )
        assert {item["target"] for item in harness.t3.delivered()} == {"ops-thread", "urgent-thread"}
