from __future__ import annotations

import base64
import json
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.clients.http import close_http_client, init_http_client
from app.core.clients.oauth import OAuthTokens
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.db.settings_models import AuditLog
from app.modules.accounts.gemini_data_sharing import (
    _run_cli,
    recheck_gemini_data_sharing,
    wait_for_pending_connect_tasks,
)
from app.modules.accounts.pulse import AccountPulseScheduler
from app.modules.accounts.repository import AccountsRepository
from app.modules.oauth.service import OauthService
from app.modules.oauth.state import OAuthState

pytestmark = pytest.mark.asyncio


class CodeAssistState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.calls: list[tuple[str, str, str, dict[str, Any] | None]] = []
        self.get_by_token: dict[str, tuple[int, dict[str, Any]]] = {}
        self.set_by_token: dict[str, tuple[int, dict[str, Any]]] = {}
        self.load_by_token: dict[str, tuple[int, dict[str, Any]]] = {}
        self.readback_after_set: dict[str, tuple[int, dict[str, Any]]] = {}
        self.gate: threading.Event | None = None


STATE = CodeAssistState()


class FakeCodeAssistHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _token(self) -> str:
        auth = self.headers.get("authorization", "")
        return auth.removeprefix("Bearer ").strip()

    def _write(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if STATE.gate is not None:
            STATE.gate.wait(timeout=5.0)
        token = self._token()
        STATE.calls.append(("GET", self.path, token, None))
        status, body = STATE.get_by_token.get(token, (200, {"cloudaicompanionProject": "proj-default"}))
        self._write(status, body)

    def do_POST(self) -> None:
        if STATE.gate is not None:
            STATE.gate.wait(timeout=5.0)
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length).decode()) if length else {}
        token = self._token()
        STATE.calls.append(("POST", self.path, token, payload))
        if self.path.endswith(":loadCodeAssist"):
            status, body = STATE.load_by_token.get(token, (200, {"cloudaicompanionProject": "proj-loaded"}))
            self._write(status, body)
            return
        if self.path.endswith(":setCodeAssistGlobalUserSetting"):
            status, body = STATE.set_by_token.get(
                token, (200, {"cloudaicompanionProject": payload.get("cloudaicompanionProject", "proj-default")})
            )
            if status < 300 and token in STATE.readback_after_set:
                STATE.get_by_token[token] = STATE.readback_after_set[token]
            self._write(status, body)
            return
        self._write(404, {"error": "unknown"})


@pytest_asyncio.fixture(name="code_assist")
async def code_assist_server(monkeypatch):
    STATE.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeCodeAssistHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    get_settings.cache_clear()
    await init_http_client()
    yield STATE
    await wait_for_pending_connect_tasks()
    await close_http_client()
    server.shutdown()
    monkeypatch.undo()
    get_settings.cache_clear()


def _fake_id_token(email: str, sub: str) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"email": email, "sub": sub}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}."


async def _add_gemini_account(
    account_id: str,
    *,
    token: str,
    email: str = "person@example.invalid",
    workspace_id: str | None = "proj-1",
    status: AccountStatus = AccountStatus.ACTIVE,
    data_sharing_state: str | None = None,
    data_sharing_checked_at=None,
    data_sharing_last_set_at=None,
    reset_at: int | None = None,
) -> None:
    encryptor = TokenEncryptor()
    async with get_background_session() as session:
        session.add(
            Account(
                id=account_id,
                email=email,
                provider="gemini",
                plan_type="google",
                workspace_id=workspace_id,
                access_token_encrypted=encryptor.encrypt(token),
                refresh_token_encrypted=encryptor.encrypt(f"refresh-{token}"),
                last_refresh=utcnow(),
                access_expires_at=utcnow() + timedelta(hours=1),
                status=status,
                reset_at=reset_at,
                data_sharing_state=data_sharing_state,
                data_sharing_checked_at=data_sharing_checked_at,
                data_sharing_last_set_at=data_sharing_last_set_at,
            )
        )
        await session.commit()


async def _get_account(account_id: str) -> Account:
    async with get_background_session() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        session.expunge(account)
        return account


async def _audit_actions() -> list[tuple[str, dict[str, Any]]]:
    async with get_background_session() as session:
        rows = (await session.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()
        return [(row.action, json.loads(row.details) if row.details else {}) for row in rows]


async def test_connect_disables_in_background_without_blocking_sign_in(async_client, code_assist):
    gate = threading.Event()
    code_assist.gate = gate
    code_assist.get_by_token["tok-connect"] = (
        200,
        {"cloudaicompanionProject": "proj-connect", "freeTierDataCollectionOptin": True},
    )
    code_assist.readback_after_set["tok-connect"] = (
        200,
        {"cloudaicompanionProject": "proj-connect", "freeTierDataCollectionOptin": False},
    )
    try:
        async with get_background_session() as session:
            service = OauthService(AccountsRepository(session))
            flow = OAuthState(
                flow_id="flow-gemini-connect",
                method="browser",
                provider="gemini",
                state_token="state-gemini",
                started_at=time.time(),
                expires_at=time.time() + 600,
            )
            tokens = OAuthTokens(
                access_token="tok-connect",
                refresh_token="ref-connect",
                id_token=_fake_id_token("secret-user@example.invalid", "sub-connect"),
                expires_in=3600,
            )
            await service._persist_tokens(tokens, flow)
        assert not gate.is_set()
    finally:
        gate.set()

    await wait_for_pending_connect_tasks()
    resp = await async_client.get("/api/accounts")
    assert resp.status_code == 200
    items = resp.json()["accounts"]
    assert len(items) == 1
    assert items[0]["dataSharingState"] == "off"
    account = await _get_account(items[0]["accountId"])
    assert account.workspace_id is None
    assert account.data_sharing_last_set_at is not None
    set_calls = [call for call in code_assist.calls if call[1].endswith(":setCodeAssistGlobalUserSetting")]
    assert len(set_calls) == 1
    assert set_calls[0][3] == {"cloudaicompanionProject": "proj-connect", "freeTierDataCollectionOptin": False}


async def test_omitted_readback_stays_unknown_and_backs_off_to_daily(db_setup, code_assist):
    t0 = utcnow()
    await _add_gemini_account("acc-omitted", token="tok-omitted", workspace_id=None)
    await _add_gemini_account("acc-404", token="tok-404", workspace_id="proj-404")
    code_assist.get_by_token["tok-omitted"] = (200, {"cloudaicompanionProject": "proj-omitted"})
    code_assist.readback_after_set["tok-omitted"] = (200, {"cloudaicompanionProject": "proj-omitted"})
    code_assist.get_by_token["tok-404"] = (404, {"error": "not found"})
    code_assist.readback_after_set["tok-404"] = (
        200,
        {"cloudaicompanionProject": "proj-404", "freeTierDataCollectionOptin": False},
    )

    out_omitted = await recheck_gemini_data_sharing(
        await _get_account("acc-omitted"), "tok-omitted", now=t0, force=True
    )
    out_404 = await recheck_gemini_data_sharing(await _get_account("acc-404"), "tok-404", now=t0, force=True)

    assert out_omitted is not None and out_omitted.before == "unknown" and out_omitted.after == "unknown"
    assert out_404 is not None and out_404.before == "unknown" and out_404.after == "off"
    acc_omitted = await _get_account("acc-omitted")
    assert acc_omitted.data_sharing_state == "unknown"
    assert acc_omitted.data_sharing_last_set_at is not None
    assert acc_omitted.workspace_id is None
    assert (await _get_account("acc-404")).data_sharing_state == "off"
    actions = [action for action, _ in await _audit_actions()]
    assert "gemini_data_sharing_reset_off" not in actions

    async def noop_probe(_account: Account, _token: str) -> tuple[int, str | None]:
        return 200, None

    code_assist.calls.clear()
    scheduler_2h = AccountPulseScheduler(
        interval_seconds=21600,
        enabled=True,
        concurrency=1,
        jitter_seconds=0.0,
        probe_sender=noop_probe,
        now=lambda: t0 + timedelta(hours=2),
    )
    await scheduler_2h.recovery_pulse_once()
    assert code_assist.calls == []

    scheduler_25h = AccountPulseScheduler(
        interval_seconds=21600,
        enabled=True,
        concurrency=1,
        jitter_seconds=0.0,
        probe_sender=noop_probe,
        now=lambda: t0 + timedelta(hours=25),
    )
    await scheduler_25h.recovery_pulse_once()
    omitted_calls = [call for call in code_assist.calls if call[2] == "tok-omitted"]
    assert len(omitted_calls) == 1
    assert omitted_calls[0][0] == "GET"
    assert (await _get_account("acc-omitted")).data_sharing_state == "unknown"
    assert (await _get_account("acc-omitted")).data_sharing_last_set_at is not None

    code_assist.calls.clear()
    code_assist.get_by_token["tok-omitted"] = (
        200,
        {"cloudaicompanionProject": "proj-omitted", "freeTierDataCollectionOptin": True},
    )
    code_assist.readback_after_set["tok-omitted"] = (
        200,
        {"cloudaicompanionProject": "proj-omitted", "freeTierDataCollectionOptin": False},
    )
    scheduler_50h = AccountPulseScheduler(
        interval_seconds=21600,
        enabled=True,
        concurrency=1,
        jitter_seconds=0.0,
        probe_sender=noop_probe,
        now=lambda: t0 + timedelta(hours=50),
    )
    await scheduler_50h.recovery_pulse_once()
    assert (await _get_account("acc-omitted")).data_sharing_state == "off"
    set_calls = [
        call
        for call in code_assist.calls
        if call[2] == "tok-omitted" and call[1].endswith(":setCodeAssistGlobalUserSetting")
    ]
    assert len(set_calls) == 1


async def test_pulse_schedule_respects_intervals_and_covers_rate_limited_accounts(db_setup, code_assist):
    now = utcnow()
    await _add_gemini_account(
        "acc-fresh-off",
        token="tok-fresh-off",
        data_sharing_state="off",
        data_sharing_checked_at=now - timedelta(hours=12),
    )
    await _add_gemini_account(
        "acc-retry-unknown",
        token="tok-retry-unknown",
        data_sharing_state="unknown",
        data_sharing_checked_at=now - timedelta(hours=2),
    )
    await _add_gemini_account(
        "acc-limited-on",
        token="tok-limited-on",
        email="private-limited@example.invalid",
        status=AccountStatus.RATE_LIMITED,
        reset_at=naive_utc_to_epoch(now + timedelta(hours=4)),
        data_sharing_state="off",
        data_sharing_checked_at=now - timedelta(hours=25),
    )
    code_assist.get_by_token["tok-retry-unknown"] = (
        200,
        {"cloudaicompanionProject": "proj-1", "freeTierDataCollectionOptin": False},
    )
    code_assist.get_by_token["tok-limited-on"] = (
        200,
        {"cloudaicompanionProject": "proj-secret-id", "freeTierDataCollectionOptin": True},
    )
    code_assist.readback_after_set["tok-limited-on"] = (
        200,
        {"cloudaicompanionProject": "proj-secret-id", "freeTierDataCollectionOptin": False},
    )

    async def noop_probe(_account: Account, _token: str) -> tuple[int, str | None]:
        return 200, None

    scheduler = AccountPulseScheduler(
        interval_seconds=60,
        enabled=True,
        concurrency=1,
        jitter_seconds=0.0,
        probe_sender=noop_probe,
        now=lambda: now,
    )
    await scheduler.pulse_once()

    tokens_called = {call[2] for call in code_assist.calls}
    assert "tok-fresh-off" not in tokens_called
    assert "tok-retry-unknown" in tokens_called
    assert "tok-limited-on" in tokens_called
    assert (await _get_account("acc-retry-unknown")).data_sharing_state == "off"
    limited = await _get_account("acc-limited-on")
    assert limited.data_sharing_state == "off"
    assert limited.status == AccountStatus.RATE_LIMITED

    audits = await _audit_actions()
    reset_audits = [details for action, details in audits if action == "gemini_data_sharing_reset_off"]
    assert reset_audits == [{"account_id": "acc-limited-on", "before": "on", "after": "off"}]
    serialized = json.dumps(audits)
    assert "private-limited@example.invalid" not in serialized
    assert "tok-limited-on" not in serialized
    assert "proj-secret-id" not in serialized


async def test_recovery_pulse_rechecks_due_on_account_and_skips_fresh_off(db_setup, code_assist):
    now = utcnow()
    await _add_gemini_account(
        "acc-rec-on",
        token="tok-rec-on",
        data_sharing_state="on",
        data_sharing_checked_at=now - timedelta(hours=2),
    )
    await _add_gemini_account(
        "acc-rec-off",
        token="tok-rec-off",
        data_sharing_state="off",
        data_sharing_checked_at=now - timedelta(hours=12),
    )
    code_assist.get_by_token["tok-rec-on"] = (
        200,
        {"cloudaicompanionProject": "proj-rec", "freeTierDataCollectionOptin": True},
    )
    code_assist.readback_after_set["tok-rec-on"] = (
        200,
        {"cloudaicompanionProject": "proj-rec", "freeTierDataCollectionOptin": False},
    )

    async def noop_probe(_account: Account, _token: str) -> tuple[int, str | None]:
        return 200, None

    scheduler = AccountPulseScheduler(
        interval_seconds=21600,
        enabled=True,
        concurrency=1,
        jitter_seconds=0.0,
        probe_sender=noop_probe,
        now=lambda: now,
    )
    await scheduler.recovery_pulse_once()

    tokens_called = {call[2] for call in code_assist.calls}
    assert "tok-rec-on" in tokens_called
    assert "tok-rec-off" not in tokens_called
    assert (await _get_account("acc-rec-on")).data_sharing_state == "off"


async def test_failures_never_degrade_account_and_record_failed_resets(db_setup, code_assist):
    earlier = utcnow() - timedelta(days=2)
    await _add_gemini_account("acc-403", token="tok-403")
    await _add_gemini_account("acc-stuck", token="tok-stuck")
    await _add_gemini_account("acc-500", token="tok-500", data_sharing_last_set_at=earlier)
    code_assist.get_by_token["tok-403"] = (
        200,
        {"cloudaicompanionProject": "proj-1", "freeTierDataCollectionOptin": True},
    )
    code_assist.set_by_token["tok-403"] = (403, {"error": "forbidden"})
    code_assist.get_by_token["tok-stuck"] = (
        200,
        {"cloudaicompanionProject": "proj-1", "freeTierDataCollectionOptin": True},
    )
    code_assist.readback_after_set["tok-stuck"] = (
        200,
        {"cloudaicompanionProject": "proj-1", "freeTierDataCollectionOptin": True},
    )
    code_assist.get_by_token["tok-500"] = (500, {"error": "boom"})

    await recheck_gemini_data_sharing(await _get_account("acc-403"), "tok-403", force=True)
    await recheck_gemini_data_sharing(await _get_account("acc-stuck"), "tok-stuck", force=True)
    await recheck_gemini_data_sharing(await _get_account("acc-500"), "tok-500", force=True)

    acc_403 = await _get_account("acc-403")
    acc_stuck = await _get_account("acc-stuck")
    acc_500 = await _get_account("acc-500")
    assert acc_403.data_sharing_state == "on" and acc_403.status == AccountStatus.ACTIVE
    assert acc_stuck.data_sharing_state == "on" and acc_stuck.status == AccountStatus.ACTIVE
    assert acc_500.data_sharing_state == "unknown" and acc_500.status == AccountStatus.ACTIVE
    assert acc_500.data_sharing_last_set_at is None
    assert acc_500.deactivation_reason is None

    failed_audits = [
        details for action, details in await _audit_actions() if action == "gemini_data_sharing_reset_failed"
    ]
    assert len(failed_audits) == 2
    assert {entry["account_id"] for entry in failed_audits} == {"acc-403", "acc-stuck"}


async def test_cli_check_and_enforce_exit_codes_and_privacy(db_setup, code_assist, capsys):
    await _add_gemini_account("acc-cli-1", token="tok-cli-1", email="hidden1@example.invalid")
    await _add_gemini_account("acc-cli-2", token="tok-cli-2", email="hidden2@example.invalid")
    code_assist.get_by_token["tok-cli-1"] = (200, {"cloudaicompanionProject": "proj-1"})
    code_assist.readback_after_set["tok-cli-1"] = (200, {"cloudaicompanionProject": "proj-1"})
    code_assist.get_by_token["tok-cli-2"] = (
        200,
        {"cloudaicompanionProject": "proj-2", "freeTierDataCollectionOptin": True},
    )
    code_assist.set_by_token["tok-cli-2"] = (403, {"error": "denied"})

    check_rc = await _run_cli(enforce=False)
    check_out = capsys.readouterr().out
    assert check_rc == 0
    assert "Account 1: Free-tier data sharing setting: unknown" in check_out
    assert "Account 2: Free-tier data sharing setting: on" in check_out
    assert "hidden1@example.invalid" not in check_out
    assert "hidden2@example.invalid" not in check_out
    assert "tok-cli-1" not in check_out

    fail_rc = await _run_cli(enforce=True)
    capsys.readouterr()
    assert fail_rc == 1

    code_assist.set_by_token["tok-cli-2"] = (200, {"cloudaicompanionProject": "proj-2"})
    code_assist.readback_after_set["tok-cli-2"] = (
        200,
        {"cloudaicompanionProject": "proj-2", "freeTierDataCollectionOptin": False},
    )
    still_unknown_rc = await _run_cli(enforce=True)
    still_unknown_out = capsys.readouterr().out
    assert still_unknown_rc == 1
    assert "off=1 on=0 unknown=1" in still_unknown_out

    code_assist.readback_after_set["tok-cli-1"] = (
        200,
        {"cloudaicompanionProject": "proj-1", "freeTierDataCollectionOptin": False},
    )
    ok_rc = await _run_cli(enforce=True)
    ok_out = capsys.readouterr().out
    assert ok_rc == 0
    assert "off=2 on=0 unknown=0" in ok_out
