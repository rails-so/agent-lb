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
from app.core.providers.grok_cli import GROK_CLI_PROVIDER_NAME
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.proxy.grok_cli_gateway import _MODELS_CACHE
from app.modules.proxy.grok_cli_quota import sync_grok_cli_accounts_quota

pytestmark = pytest.mark.asyncio


class FakeGrokCliState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []
        self.token_status: dict[str, int] = {}
        self.token_billing: dict[str, dict[str, Any]] = {}
        self.discovered_models: list[str] = ["grok-4.7", "grok-4.6", "grok-5-beta", "grok-5"]


CLI_STATE = FakeGrokCliState()


class FakeGrokCliHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, body: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        CLI_STATE.requests.append(("GET", self.path, None, headers))
        auth = headers.get("authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        if self.path.startswith("/v1/billing"):
            billing = CLI_STATE.token_billing.get(
                token,
                {
                    "creditUsagePercent": 15.0,
                    "planName": "SuperGrok CLI",
                    "currentPeriod": {
                        "start": "2027-01-01T00:00:00Z",
                        "end": (datetime.now(timezone.utc) + timedelta(days=5)).isoformat(),
                    },
                },
            )
            self._send_json(200, billing)
            return
        if self.path == "/v1/models":
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [{"id": mid, "object": "model"} for mid in CLI_STATE.discovered_models],
                },
            )
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = None
        headers = {k.lower(): v for k, v in self.headers.items()}
        CLI_STATE.requests.append(("POST", self.path, payload, headers))
        token = headers.get("authorization", "").removeprefix("Bearer ").strip()

        if self.path.startswith("/aiserver.v1.DashboardService/GetSandUsageStatus"):
            billing = CLI_STATE.token_billing.get(
                token,
                {
                    "usagePercent": 22.5,
                    "hasAvailableUsage": True,
                    "nextResetTimestampUtc": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat(),
                    "grokPlanLabel": "Grok Bot Plan",
                    "cursorPlanName": "Ultra",
                },
            )
            self._send_json(200, billing)
            return

        forced = CLI_STATE.token_status.get(token)
        if forced is not None:
            extra = {"retry-after": "30"} if forced == 429 else None
            self._send_json(forced, {"error": {"message": f"forced_{forced}"}}, extra_headers=extra)
            return

        model = payload.get("model") if isinstance(payload, dict) else "grok-cli"
        if isinstance(payload, dict) and payload.get("stream"):
            events = (
                f'data: {json.dumps({"type": "response.output_text.delta", "delta": f"ok:{token}:{model}"})}\n\n'
                f'data: {json.dumps({"type": "response.completed", "response": {"model": model, "usage": {"input_tokens": 12, "output_tokens": 8}}})}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(events)))
            self.end_headers()
            self.wfile.write(events)
            return

        self._send_json(
            200,
            {
                "id": f"resp-{token}",
                "model": model,
                "served_by_token": token,
                "path": self.path,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )


@pytest_asyncio.fixture
async def fake_grok_cli_server():
    CLI_STATE.reset()
    _MODELS_CACHE.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGrokCliHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    settings = get_settings()
    old_cli = settings.grok_cli_upstream_base_url
    old_cursor = settings.grok_cli_cursor_upstream_base_url
    base = f"http://127.0.0.1:{port}"
    object.__setattr__(settings, "grok_cli_upstream_base_url", base)
    object.__setattr__(settings, "grok_cli_cursor_upstream_base_url", base)
    try:
        yield base
    finally:
        object.__setattr__(settings, "grok_cli_upstream_base_url", old_cli)
        object.__setattr__(settings, "grok_cli_cursor_upstream_base_url", old_cursor)
        _MODELS_CACHE.clear()
        server.shutdown()
        server.server_close()


async def _import_seat(
    async_client,
    *,
    token: str,
    seat_kind: str = "xai",
    email: str | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    resp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={
            "accessToken": token,
            "seatKind": seat_kind,
            "email": email,
            "alias": alias,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["imported"][0]


async def test_grok_cli_import_auth_json_and_ssrf_rejection(async_client):
    bad = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={
            "accessToken": "tok-ssrf",
            "seatKind": "xai",
            "apiOrigin": "https://evil.example.com",
        },
    )
    assert bad.status_code == 400

    resp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={
            "authJson": {
                "cursor::session": {
                    "key": "cursor-seat-tok-1",
                    "refresh_token": "cursor-seat-rt-1",
                    "auth_mode": "oauth",
                    "email": "cursor-seat@example.com",
                    "api_origin": "https://api2.cursor.sh",
                },
                "https://cli-chat-proxy.grok.com::oauth": {
                    "key": "xai-seat-tok-1",
                    "refresh_token": "xai-seat-rt-1",
                    "auth_mode": "oauth",
                    "email": "xai-seat@example.com",
                    "oidc_issuer": "https://accounts.x.ai",
                },
                "https://api.x.ai::api_key": {
                    "key": "ignored-paid-api-key",
                    "auth_mode": "api_key",
                },
            }
        },
    )
    assert resp.status_code == 200, resp.text
    imported = resp.json()["imported"]
    assert len(imported) == 2
    assert {item["seatType"] for item in imported} == {"cursor", "xai"}


async def test_grok_cli_sticky_affinity_and_header_hygiene(async_client, fake_grok_cli_server):
    await _import_seat(async_client, token="xai-seat-alpha", email="alpha@example.com")
    await _import_seat(async_client, token="xai-seat-beta", email="beta@example.com")

    tokens_seen: list[str] = []
    for header_name, thread_val in (
        ("x-agent-lb-thread", "thread-sticky-1"),
        ("x-agent-lb-thread", "thread-sticky-1"),
        ("x-agent-lb-thread", "thread-sticky-1"),
    ):
        resp = await async_client.post(
            "/v1/responses",
            headers={header_name: thread_val, "x-agent-lb-internal": "strip-me"},
            json={"model": "grok-4.7", "input": "hello"},
        )
        assert resp.status_code == 200, resp.text
        tokens_seen.append(resp.json()["served_by_token"])

    assert len(set(tokens_seen)) == 1
    post_reqs = [req for req in CLI_STATE.requests if req[0] == "POST" and req[1] == "/v1/responses"]
    assert len(post_reqs) == 3
    for _, _, _, hdrs in post_reqs:
        assert "x-agent-lb-thread" not in hdrs
        assert "x-agent-lb-internal" not in hdrs
        assert hdrs["authorization"] == f"Bearer {tokens_seen[0]}"

    for header_name in ("session-id", "thread-id"):
        r1 = await async_client.post(
            "/v1/responses",
            headers={header_name: f"sticky-{header_name}"},
            json={"model": "grok-4.6", "input": "turn 1"},
        )
        r2 = await async_client.post(
            "/v1/responses",
            headers={header_name: f"sticky-{header_name}"},
            json={"model": "grok-4.6", "input": "turn 2"},
        )
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["served_by_token"] == r2.json()["served_by_token"]


async def test_grok_cli_failover_on_429_503_and_s11_401(async_client, fake_grok_cli_server):
    seat_a = await _import_seat(async_client, token="seat-fail-a", email="fail-a@example.com")
    await _import_seat(async_client, token="seat-fail-b", email="fail-b@example.com")

    first = await async_client.post(
        "/v1/responses",
        headers={"x-agent-lb-thread": "failover-thread"},
        json={"model": "grok-4.7", "input": "pin me"},
    )
    assert first.status_code == 200
    pinned_token = first.json()["served_by_token"]
    other_token = "seat-fail-b" if pinned_token == "seat-fail-a" else "seat-fail-a"

    CLI_STATE.token_status[pinned_token] = 429
    second = await async_client.post(
        "/v1/responses",
        headers={"x-agent-lb-thread": "failover-thread"},
        json={"model": "grok-4.7", "input": "failover now"},
    )
    assert second.status_code == 200, second.text
    assert second.json()["served_by_token"] == other_token

    CLI_STATE.token_status.clear()
    await _import_seat(async_client, token="seat-fail-c", email="fail-c@example.com")
    CLI_STATE.token_status[other_token] = 401
    third = await async_client.post(
        "/v1/chat/completions",
        json={"model": "grok-5-beta", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert third.status_code == 200, third.text
    assert third.json()["served_by_token"] == "seat-fail-c"

    async with get_background_session() as session:
        refreshed = await session.scalar(select(Account).where(Account.id == seat_a["accountId"]))
        assert refreshed is not None
        assert refreshed.status != AccountStatus.DEACTIVATED


async def test_grok_cli_dynamic_models_streaming_and_endpoints(async_client, fake_grok_cli_server):
    await _import_seat(async_client, token="xai-dynamic-1", email="dyn@example.com")

    models_resp = await async_client.get("/grok-cli/v1/models")
    assert models_resp.status_code == 200
    model_ids = {item["id"] for item in models_resp.json()["data"]}
    assert {"grok-4.7", "grok-4.6", "grok-4.5", "grok-5-beta", "grok-5"}.issubset(model_ids)

    v1_models = await async_client.get("/v1/models")
    assert v1_models.status_code == 200
    v1_ids = {item["id"] for item in v1_models.json()["data"]}
    assert {"grok-4.7", "grok-5-beta", "grok-5"}.issubset(v1_ids)

    future = await async_client.post(
        "/v1/responses",
        json={"model": "grok-6-preview", "input": "future model", "stream": True},
    )
    assert future.status_code == 200
    assert "ok:xai-dynamic-1:grok-6-preview" in future.text

    msg = await async_client.post(
        "/v1/messages",
        json={
            "model": "grok-5",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert msg.status_code == 200, msg.text
    assert msg.json()["model"] == "grok-5"


async def test_grok_cli_weekly_quota_sync_and_pools(async_client, fake_grok_cli_server):
    seat_exhausted = await _import_seat(async_client, token="xai-quota-full", email="full@example.com")
    await _import_seat(async_client, token="xai-quota-fresh", email="fresh@example.com")
    await _import_seat(async_client, token="cursor-quota-ok", seat_kind="cursor", email="cur@example.com")

    reset_iso = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    CLI_STATE.token_billing["xai-quota-full"] = {
        "creditUsagePercent": 100.0,
        "planName": "SuperGrok CLI",
        "currentPeriod": {"end": reset_iso},
    }
    CLI_STATE.token_billing["xai-quota-fresh"] = {
        "creditUsagePercent": 20.0,
        "planName": "SuperGrok CLI",
        "currentPeriod": {"end": reset_iso},
    }
    CLI_STATE.token_billing["cursor-quota-ok"] = {
        "usagePercent": 10.0,
        "hasAvailableUsage": True,
        "nextResetTimestampUtc": reset_iso,
        "grokPlanLabel": "Grok Bot Plan",
        "cursorPlanName": "Ultra",
    }

    synced = await sync_grok_cli_accounts_quota()
    assert synced == 3

    async with get_background_session() as session:
        full_acc = await session.scalar(select(Account).where(Account.id == seat_exhausted["accountId"]))
        assert full_acc is not None
        assert full_acc.status == AccountStatus.QUOTA_EXCEEDED

    resp = await async_client.post(
        "/v1/responses",
        json={"model": "grok-4.7", "input": "route around exhausted"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["served_by_token"] == "xai-quota-fresh"

    pools_resp = await async_client.get("/api/pools")
    assert pools_resp.status_code == 200
    grok_pools = [p for p in pools_resp.json()["pools"] if p["id"] == "grok"]
    assert len(grok_pools) == 1
    assert grok_pools[0]["provider"] == GROK_CLI_PROVIDER_NAME
    assert grok_pools[0]["kind"] == "cli_seat"
    assert grok_pools[0]["accounts"] == 3
    assert grok_pools[0]["eligibleAccounts"] == 2


async def test_grok_cli_cursor_passthrough_and_grok_api_isolation(async_client, fake_grok_cli_server):
    await _import_seat(async_client, token="xai-iso-1", seat_kind="xai", email="iso-xai@example.com")
    await _import_seat(async_client, token="cursor-pass-1", seat_kind="cursor", email="cur1@example.com")
    await _import_seat(async_client, token="cursor-pass-2", seat_kind="cursor", email="cur2@example.com")

    CLI_STATE.token_status["cursor-pass-1"] = 503
    cur = await async_client.post(
        "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat",
        headers={"connect-protocol-version": "1", "x-agent-lb-thread": "cursor-thread-1"},
        json={"model": "grok-4.7"},
    )
    assert cur.status_code == 200, cur.text
    assert cur.json()["served_by_token"] == "cursor-pass-2"

    explicit_api = await async_client.post(
        "/v1/responses",
        headers={"x-agent-lb-provider": "grok-api"},
        json={"model": "grok-4.7", "input": "must hit grok-api deny-by-default"},
    )
    assert explicit_api.status_code == 403
