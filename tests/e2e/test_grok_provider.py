from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers.grok import GROK_PROVIDER_NAME
from app.core.providers.grok_body import GrokResponsesBody
from app.core.providers.request_body import prepare_provider_body
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.request_models import RequestLog
from app.db.session import get_background_session
from app.modules.accounts.probes import ProbeVerdict, classify_probe_result
from app.modules.accounts.pulse_backend import default_probe_sender
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyCreateData, LimitRuleInput
from app.modules.pools.grok_weekly import (
    _grok_cli_credentials,
    _is_trusted_https_url,
    collect_grok_usage,
    grok_pool,
    usage_reading,
)

pytestmark = pytest.mark.asyncio


class FakeGrokState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []
        self.next_status: int = 200
        self.next_json: dict[str, Any] | None = None
        self.next_sse: list[str] | None = None


STATE = FakeGrokState()


class FakeGrokHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        STATE.requests.append(("GET", self.path, None, headers))
        auth = headers.get("authorization", "")
        if auth == "Bearer xai-bad-key":
            raw = json.dumps(
                {
                    "code": "invalid-argument",
                    "error": "Incorrect API key provided. You can obtain an API key from https://console.x.ai.",
                }
            ).encode()
            self.send_response(400)
        else:
            raw = json.dumps({"object": "list", "data": [{"id": "grok-4.7"}]}).encode()
            self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length).decode()) if length else {}
        headers = {k.lower(): v for k, v in self.headers.items()}
        STATE.requests.append(("POST", self.path, payload, headers))
        if STATE.next_sse is not None:
            chunks = STATE.next_sse
            STATE.next_sse = None
            raw = "".join(chunks).encode()
            self.send_response(STATE.next_status)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        body = STATE.next_json if STATE.next_json is not None else {}
        STATE.next_json = None
        raw = json.dumps(body).encode()
        self.send_response(STATE.next_status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest_asyncio.fixture(name="fake_grok")
async def fake_grok_server(monkeypatch):
    STATE.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGrokHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENT_LB_GROK_UPSTREAM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    get_settings.cache_clear()
    yield STATE
    server.shutdown()
    monkeypatch.undo()
    get_settings.cache_clear()


async def _add_grok_account(
    account_id: str = "grok-acc-1",
    *,
    api_key: str = "xai-test-key",
    status: AccountStatus = AccountStatus.ACTIVE,
) -> Account:
    encryptor = TokenEncryptor()
    account = Account(
        id=account_id,
        email=f"{account_id}@example.invalid",
        provider=GROK_PROVIDER_NAME,
        plan_type="grok-api",
        access_token_encrypted=encryptor.encrypt(api_key),
        refresh_token_encrypted=encryptor.encrypt(api_key),
        last_refresh=utcnow(),
        access_expires_at=utcnow() + timedelta(days=365),
        status=status,
    )
    async with get_background_session() as session:
        session.add(account)
        await session.commit()
    return account


async def _create_grok_api_key(
    *,
    name: str = "grok-test-key",
    allowed_models: list[str] | None = None,
    cap_microdollars: int = 5_000_000,
) -> str:
    models = ["grok-4.7", "grok-5-beta"] if allowed_models is None else allowed_models
    async with get_background_session() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        created = await service.create_key(
            ApiKeyCreateData(
                name=name,
                allowed_models=models,
                limits=[LimitRuleInput(limit_type="cost_usd", limit_window="daily", max_value=cap_microdollars)],
            )
        )
        return created.key


async def _request_logs() -> list[RequestLog]:
    async with get_background_session() as session:
        rows = list((await session.execute(select(RequestLog).order_by(RequestLog.id))).scalars().all())
        session.expunge_all()
        return rows


async def test_grok_chat_completions_accounts_for_reasoning_and_cached_tokens(async_client, fake_grok):
    await _add_grok_account()
    key = await _create_grok_api_key(allowed_models=["grok-4.7"])
    fake_grok.next_json = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "grok-4.7",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 100_000,
            "completion_tokens": 10_000,
            "total_tokens": 150_000,
            "prompt_tokens_details": {"cached_tokens": 80_000},
            "completion_tokens_details": {"reasoning_tokens": 40_000},
        },
    }
    resp = await async_client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {key}",
            "x-agent-lb-upstream-path": "v1/responses",
        },
        json={
            "model": "grok-4.7",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        },
    )
    assert resp.status_code == 200
    assert len(fake_grok.requests) == 1
    method, path, _, _ = fake_grok.requests[0]
    assert method == "POST"
    assert path == "/v1/chat/completions"

    logs = await _request_logs()
    assert len(logs) == 1
    assert logs[0].input_tokens == 100_000
    assert logs[0].cached_input_tokens == 80_000
    assert logs[0].output_tokens == 50_000
    assert logs[0].cost_usd == pytest.approx(0.38, rel=1e-6)


async def test_grok_responses_does_not_double_count_reasoning_and_keeps_route(async_client, fake_grok):
    await _add_grok_account()
    key = await _create_grok_api_key(allowed_models=["grok-5-beta"])
    fake_grok.next_json = {
        "id": "resp-1",
        "object": "response",
        "model": "grok-5-beta",
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}],
        "usage": {
            "input_tokens": 100_000,
            "output_tokens": 20_000,
            "total_tokens": 120_000,
            "input_tokens_details": {"cached_tokens": 50_000},
            "output_tokens_details": {"reasoning_tokens": 10_000},
        },
    }
    resp = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "grok-5-beta",
            "input": "hello",
            "stream": False,
        },
    )
    assert resp.status_code == 200
    assert len(fake_grok.requests) == 1
    method, path, _, _ = fake_grok.requests[0]
    assert method == "POST"
    assert path == "/v1/responses"

    logs = await _request_logs()
    assert len(logs) == 1
    assert logs[0].input_tokens == 100_000
    assert logs[0].cached_input_tokens == 50_000
    assert logs[0].output_tokens == 20_000
    assert logs[0].cost_usd == pytest.approx(0.115, rel=1e-6)


async def test_grok_validation_rejects_priority_service_tier_multi_choice_and_bad_max_tokens(async_client, fake_grok):
    await _add_grok_account()
    key = await _create_grok_api_key()
    headers = {"Authorization": f"Bearer {key}"}
    resp_chat = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "service_tier": "priority",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    resp_responses = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-5-beta",
            "service_tier": "priority",
            "input": "hi",
        },
    )
    resp_n = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "n": 2,
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    resp_bad_max = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-5-beta",
            "max_output_tokens": "not-an-int",
            "input": "hi",
        },
    )
    assert resp_chat.status_code == 400
    assert resp_responses.status_code == 400
    assert resp_n.status_code == 400
    assert resp_bad_max.status_code == 400
    assert len(fake_grok.requests) == 0


async def test_grok_responses_stream_failure_logs_error(async_client, fake_grok):
    await _add_grok_account()
    key = await _create_grok_api_key(allowed_models=["grok-5-beta"])
    fake_grok.next_sse = [
        'event: response.failed\ndata: {"type":"response.failed","response":{"status":"failed","error":{"code":"rate_limit_exceeded","message":"slow down"}}}\n\n',
    ]
    resp = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "grok-5-beta",
            "input": "hi",
            "stream": True,
        },
    )
    assert resp.status_code == 200
    logs = await _request_logs()
    assert len(logs) == 1
    assert logs[0].status == "error"
    assert logs[0].error_code == "stream_error_rate_limit_exceeded"


async def test_grok_health_probe_uses_free_models_endpoint(async_client, fake_grok):
    good_account = await _add_grok_account("grok-good", api_key="xai-test-key")
    status_ok, msg_ok = await default_probe_sender(good_account, "xai-test-key")
    assert status_ok == 200
    assert msg_ok is None
    assert classify_probe_result(status_ok, msg_ok) == ProbeVerdict.HEALTHY

    status_bad, msg_bad = await default_probe_sender(good_account, "xai-bad-key")
    assert status_bad == 401
    assert msg_bad is not None and "incorrect api key" in msg_bad.lower()
    assert classify_probe_result(status_bad, msg_bad) == ProbeVerdict.DISCONNECTED

    resp = await async_client.post(f"/api/accounts/{good_account.id}/probe")
    assert resp.status_code == 200
    assert resp.json()["probeStatusCode"] == 200
    assert [(method, path) for method, path, _, _ in fake_grok.requests] == [
        ("GET", "/v1/models"),
        ("GET", "/v1/models"),
        ("GET", "/v1/models"),
    ]


async def test_prepare_provider_body_preserves_grok_responses_marker_after_sanitization():
    body = GrokResponsesBody(
        {
            "model": "grok-5-beta",
            "input": "hi",
            "messages": [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
                    ],
                },
                {"role": "user", "content": "next"},
            ],
        }
    )
    prepared = prepare_provider_body(GROK_PROVIDER_NAME, "grok-5-beta", body, {})
    assert isinstance(prepared, GrokResponsesBody)


async def test_grok_weekly_s11_and_malformed_url_handling(tmp_path, monkeypatch):
    now = datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="missing_usage_percent"):
        usage_reading({}, now, "grok_cli:xai")
    assert not _is_trusted_https_url("https://[::1", ("x.ai", "grok.com"))

    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "cursor::session": {"key": "tok-bad", "api_origin": "https://[::1"},
                "https://[::1::session": {"key": "tok-bad2", "oidc_issuer": "https://[::1"},
                "https://accounts.x.ai::session": {"key": "tok-ok", "oidc_issuer": "https://accounts.x.ai"},
            }
        ),
        encoding="utf-8",
    )
    usage_file = tmp_path / "grok.json"
    good_reading = {
        "observedAt": now.isoformat(),
        "credentialSource": "grok_cli:xai",
        "usedPercent": 100.0,
        "resetsAt": (now + timedelta(days=2)).isoformat(),
        "hasAvailableUsage": False,
        "plan": "SuperGrok",
    }
    usage_file.write_text(json.dumps(good_reading), encoding="utf-8")
    monkeypatch.setenv("AGENT_LB_GROK_AUTH", str(auth_file))
    monkeypatch.setenv("AGENT_LB_GROK_USAGE", str(usage_file))
    monkeypatch.setenv("SEAT_HOME", str(tmp_path / "empty-seats"))

    creds = _grok_cli_credentials()
    assert len(creds) == 1
    assert creds[0][0] == "xai"
    assert creds[0][1] == "tok-ok"

    auth_file.write_text("{}", encoding="utf-8")
    preserved = collect_grok_usage(usage_file, now=now)
    assert preserved["usedPercent"] == 100.0
    assert preserved["hasAvailableUsage"] is False
    assert "lastError" in preserved
    pool = grok_pool(usage_file, now=now)
    assert pool is not None
    assert pool.status == "exhausted"
    assert pool.eligible_accounts == 0
