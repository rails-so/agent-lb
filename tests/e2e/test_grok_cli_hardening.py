from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers import ANTHROPIC_PROVIDER_NAME
from app.core.providers.grok_cli import GROK_CLI_PROVIDER_NAME, is_trusted_grok_cli_origin
from app.core.resilience.overload import is_proxy_path
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.request_models import RequestLog
from app.db.session import get_background_session
from app.modules.proxy.grok_cli_gateway import _MODELS_CACHE

pytestmark = pytest.mark.asyncio


class _HardeningState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.token_status: dict[str, int] = {}
        self.token_raw_error: dict[str, tuple[int, bytes]] = {}
        self.large_json_tokens: set[str] = set()
        self.no_usage_tokens: set[str] = set()
        self.redirect_tokens: set[str] = set()


_STATE = _HardeningState()


class _HardeningHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        _STATE.requests.append(("GET", self.path, headers))
        raw = json.dumps({"object": "list", "data": [{"id": "grok-4.7"}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        if length:
            self.rfile.read(length)
        headers = {k.lower(): v for k, v in self.headers.items()}
        _STATE.requests.append(("POST", self.path, headers))
        token = headers.get("authorization", "").removeprefix("Bearer ").strip()

        if token in _STATE.redirect_tokens:
            self.send_response(307)
            self.send_header("location", "http://127.0.0.1:9/stolen")
            self.send_header("content-length", "0")
            self.end_headers()
            return

        if token in _STATE.token_raw_error:
            status_code, raw_bytes = _STATE.token_raw_error[token]
            self.send_response(status_code)
            self.send_header("content-type", "application/octet-stream")
            self.send_header("content-length", str(len(raw_bytes)))
            self.end_headers()
            self.wfile.write(raw_bytes)
            return

        forced = _STATE.token_status.get(token)
        if forced is not None:
            raw = json.dumps({"error": {"message": f"forced_{forced}"}}).encode("utf-8")
            self.send_response(forced)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        payload: dict[str, object] = {
            "id": f"resp-{token}",
            "model": "grok-4.7",
            "served_by_token": token,
        }
        if token not in _STATE.no_usage_tokens:
            payload["usage"] = {"input_tokens": 10, "output_tokens": 5}
        if token in _STATE.large_json_tokens:
            payload["padding"] = "x" * 210_000
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("set-cookie", "session=upstream-secret-cookie; HttpOnly")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest_asyncio.fixture
async def hardening_upstream():
    _STATE.reset()
    _MODELS_CACHE.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HardeningHandler)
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


async def test_grok_cli_401_and_near_expiry_never_overwrite_access_token(async_client, hardening_upstream):
    near_expiry = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
    imp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={
            "accessToken": "ACCESS-KEEP-1",
            "refreshToken": "REFRESH-NEVER-SEND-1",
            "seatKind": "xai",
            "email": "keep1@example.com",
            "expiresAt": near_expiry,
        },
    )
    assert imp.status_code == 200, imp.text
    account_id = imp.json()["imported"][0]["accountId"]

    ok_resp = await async_client.post(
        "/grok-cli/v1/responses",
        json={"model": "grok-4.7", "input": "near expiry check"},
    )
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["served_by_token"] == "ACCESS-KEEP-1"

    _STATE.token_status["ACCESS-KEEP-1"] = 401
    err_resp = await async_client.post(
        "/grok-cli/v1/responses",
        json={"model": "grok-4.7", "input": "trigger 401"},
    )
    assert err_resp.status_code == 401
    seen_auths = [hdrs.get("authorization") for _, _, hdrs in _STATE.requests]
    assert all(auth != "Bearer REFRESH-NEVER-SEND-1" for auth in seen_auths)

    encryptor = TokenEncryptor()
    async with get_background_session() as session:
        row = await session.scalar(select(Account).where(Account.id == account_id))
        assert row is not None
        assert encryptor.decrypt(row.access_token_encrypted) == "ACCESS-KEEP-1"


async def test_grok_cli_enforces_api_key_limits_and_logs_api_key_id(async_client, hardening_upstream):
    imp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "xai-limit-seat", "seatKind": "xai", "email": "lim@example.com"},
    )
    assert imp.status_code == 200

    settings_resp = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert settings_resp.status_code == 200

    key_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "grok-cli-capped",
            "limits": [{"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 10}],
        },
    )
    assert key_resp.status_code == 200, key_resp.text
    key_data = key_resp.json()
    raw_key = key_data["key"]
    key_id = key_data["id"]

    first = await async_client.post(
        "/grok-cli/v1/responses",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "grok-4.7", "input": "first"},
    )
    assert first.status_code == 200, first.text

    second = await async_client.post(
        "/grok-cli/v1/responses",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "grok-4.7", "input": "second"},
    )
    assert second.status_code == 429, second.text

    async with get_background_session() as session:
        logs = (
            await session.execute(
                select(RequestLog).where(RequestLog.provider == GROK_CLI_PROVIDER_NAME)
            )
        ).scalars().all()
        assert any(log.api_key_id == key_id for log in logs)


async def test_grok_cli_cursor_allowlist_and_model_gate(async_client, hardening_upstream):
    imp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "cursor-allow-1", "seatKind": "cursor", "email": "cur-allow@example.com"},
    )
    assert imp.status_code == 200

    blocked = await async_client.post(
        "/grok-cli/cursor/aiserver.v1.DashboardService/CreateUserApiKey",
        json={"name": "backdoor"},
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "cursor_path_not_allowed"

    settings_resp = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert settings_resp.status_code == 200
    restricted = await async_client.post(
        "/api/api-keys/",
        json={"name": "gpt-only", "allowedModels": ["gpt-5.4"]},
    )
    assert restricted.status_code == 200
    restricted_key = restricted.json()["key"]

    denied_model = await async_client.post(
        "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat",
        headers={"Authorization": f"Bearer {restricted_key}"},
        json={"model": "grok-4.7"},
    )
    assert denied_model.status_code == 403


async def test_grok_cli_firewall_overload_headers_and_no_redirect(async_client, hardening_upstream):
    assert is_proxy_path("/grok-cli/v1/responses") is True
    assert is_trusted_grok_cli_origin("https://evil.com\\@api.x.ai", "xai") is False
    assert is_trusted_grok_cli_origin("https://api.x.ai:8443", "xai") is False
    assert is_trusted_grok_cli_origin("https://api.x.ai", "xai") is True

    imp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "xai-hdr-1", "seatKind": "xai", "email": "hdr1@example.com"},
    )
    assert imp.status_code == 200

    resp = await async_client.post(
        "/grok-cli/v1/responses",
        headers={
            "cf-access-client-secret": "cf-secret",
            "x-goog-api-key": "goog-secret",
            "x-forwarded-for": "1.2.3.4",
            "cookie": "sid=secret",
        },
        json={"model": "grok-4.7", "input": "headers"},
    )
    assert resp.status_code == 200
    assert "set-cookie" not in {k.lower() for k in resp.headers}
    _, _, sent_headers = _STATE.requests[-1]
    assert "cf-access-client-secret" not in sent_headers
    assert "x-goog-api-key" not in sent_headers
    assert "x-forwarded-for" not in sent_headers
    assert "cookie" not in sent_headers

    _STATE.redirect_tokens.add("xai-hdr-1")
    redir = await async_client.post(
        "/grok-cli/v1/responses",
        json={"model": "grok-4.7", "input": "no redirect"},
    )
    assert redir.status_code == 307

    fw = await async_client.post("/api/firewall/ips", json={"ipAddress": "10.99.99.1"})
    assert fw.status_code == 200, fw.text
    blocked_ip = await async_client.post(
        "/grok-cli/v1/responses",
        json={"model": "grok-4.7", "input": "blocked by firewall"},
    )
    assert blocked_ip.status_code == 403
    assert blocked_ip.json()["error"]["code"] == "ip_forbidden"


async def test_grok_cli_import_no_secret_echo_and_no_cross_provider_overwrite(async_client):
    bad_type = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"authJson": "SECRET-MARKER-9999"},
    )
    assert bad_type.status_code == 400
    assert "SECRET-MARKER-9999" not in bad_type.text

    bad_exp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "SECRET-EXP-8888", "expiresAt": 1e30},
    )
    assert bad_exp.status_code == 400
    assert "SECRET-EXP-8888" not in bad_exp.text

    encryptor = TokenEncryptor()
    async with get_background_session() as session:
        claude_acc = Account(
            id="claude-existing-1",
            provider=ANTHROPIC_PROVIDER_NAME,
            chatgpt_account_id="claude-sub-1",
            email="shared-owner@example.com",
            workspace_id=None,
            plan_type="max",
            access_token_encrypted=encryptor.encrypt("CLAUDE-ORIG-TOKEN"),
            refresh_token_encrypted=encryptor.encrypt("CLAUDE-ORIG-REFRESH"),
            id_token_encrypted=None,
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        )
        session.add(claude_acc)
        await session.commit()

    imp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={
            "accessToken": "GROK-CLI-SHARED-EMAIL",
            "seatKind": "xai",
            "email": "shared-owner@example.com",
        },
    )
    assert imp.status_code == 200, imp.text

    async with get_background_session() as session:
        all_rows = (
            await session.execute(select(Account).where(Account.email == "shared-owner@example.com"))
        ).scalars().all()
        assert len(all_rows) == 2
        by_provider = {row.provider: row for row in all_rows}
        assert ANTHROPIC_PROVIDER_NAME in by_provider
        assert GROK_CLI_PROVIDER_NAME in by_provider
        assert encryptor.decrypt(by_provider[ANTHROPIC_PROVIDER_NAME].access_token_encrypted) == "CLAUDE-ORIG-TOKEN"


async def test_grok_cli_rotation_probe_cursor_bypass_and_edge_cases(async_client, hardening_upstream):
    first = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "ROTATE-A", "accountId": "u1", "seatKind": "xai"},
    )
    assert first.status_code == 200, first.text
    first_id = first.json()["imported"][0]["accountId"]

    second = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "ROTATE-B", "accountId": "u1", "seatKind": "xai"},
    )
    assert second.status_code == 200, second.text
    assert second.json()["imported"][0]["accountId"] == first_id
    encryptor = TokenEncryptor()
    async with get_background_session() as session:
        rows = (await session.execute(select(Account).where(Account.provider == GROK_CLI_PROVIDER_NAME))).scalars().all()
        assert len(rows) == 1
        assert encryptor.decrypt(rows[0].access_token_encrypted) == "ROTATE-B"

    probe = await async_client.post(f"/api/accounts/{first_id}/probe")
    assert probe.status_code == 200, probe.text
    assert any(method == "GET" and path == "/v1/models" for method, path, _ in _STATE.requests)

    bad_exp = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "TOK-BIG-EXP", "expiresAt": int("9" * 400)},
    )
    assert bad_exp.status_code == 400

    bad_non_ascii = await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "tok-non-ascii-\u00e9"},
    )
    assert bad_non_ascii.status_code == 400

    await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "HEALTHY-FAILOVER", "seatKind": "xai"},
    )
    _STATE.token_raw_error["ROTATE-B"] = (500, b"\xff\xfe\x80\x81")
    failover = await async_client.post(
        "/grok-cli/v1/responses",
        json={"model": "grok-4.7", "input": "binary 500 failover"},
    )
    assert failover.status_code == 200, failover.text
    assert failover.json()["served_by_token"] == "HEALTHY-FAILOVER"

    await async_client.post(
        "/api/accounts/import/grok-cli",
        json={"accessToken": "CURSOR-GATE-1", "seatKind": "cursor"},
    )
    await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    key_allowed = (
        await async_client.post("/api/api-keys/", json={"name": "grok47-only", "allowedModels": ["grok-4.7"]})
    ).json()["key"]
    key_enforced = (
        await async_client.post("/api/api-keys/", json={"name": "grok47-enforced", "enforcedModel": "grok-4.7"})
    ).json()["key"]

    r_nested = await async_client.post(
        "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat?key=dropme",
        headers={"Authorization": f"Bearer {key_allowed}"},
        json={"modelDetails": {"modelName": "claude-opus-5"}},
    )
    assert r_nested.status_code == 403

    r_binary = await async_client.post(
        "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat",
        headers={"Authorization": f"Bearer {key_allowed}", "content-type": "application/connect+proto"},
        content=b"\x00\x00\x00\x00\x05hello",
    )
    assert r_binary.status_code == 403

    r_enforced = await async_client.post(
        "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat",
        headers={"Authorization": f"Bearer {key_enforced}"},
        json={"model": "grok-5"},
    )
    assert r_enforced.status_code == 403

    for bypass_body in (
        b'{"model":"grok-4.7","modelDetails":{"modelName":"claude-opus-5"}}',
        b'{"model":"grok-4.7","modelDetails":{"model_name":"claude-opus-5"}}',
        b'{"model":"grok-4.7","model_details":{"model_name":"claude-opus-5"}}',
        b'{"model":"grok-4.7","model":"claude-opus-5"}',
        b'{"model":"grok-4.7","requestedModel":{"modelId":"claude-opus-5"}}',
        b'{"model":"grok-4.7","modelDetails":{"modelId":"claude-opus-5"}}',
    ):
        for rpc_path in (
            "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat",
            "/grok-cli/cursor/agent.v1.AgentService/Run",
            "/grok-cli/cursor/agent.v1.AgentService/RunSSE",
        ):
            r_bypass = await async_client.post(
                rpc_path,
                headers={"Authorization": f"Bearer {key_allowed}", "content-type": "application/json"},
                content=bypass_body,
            )
            assert r_bypass.status_code == 403

    for rpc_path in (
        "/grok-cli/cursor/agent.v1.AgentService/Run",
        "/grok-cli/cursor/agent.v1.AgentService/RunSSE",
    ):
        r_run_ok = await async_client.post(
            rpc_path,
            headers={"Authorization": f"Bearer {key_allowed}"},
            json={"requestedModel": {"modelId": "grok-4.7"}},
        )
        assert r_run_ok.status_code == 200, r_run_ok.text

    r_ok_cursor = await async_client.post(
        "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat?key=should-be-stripped",
        headers={"Authorization": f"Bearer {key_allowed}"},
        json={"modelDetails": {"modelName": "grok-4.7"}},
    )
    assert r_ok_cursor.status_code == 200, r_ok_cursor.text
    assert _STATE.requests[-1][1] == "/aiserver.v1.ChatService/StreamUnifiedChat"

    _STATE.no_usage_tokens.add("CURSOR-GATE-1")
    no_usage_key = (
        await async_client.post(
            "/api/api-keys/",
            json={
                "name": "cursor-no-usage-cap",
                "limits": [{"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 100000}],
            },
        )
    ).json()["key"]
    for _ in range(15):
        r_nu = await async_client.post(
            "/grok-cli/cursor/aiserver.v1.ChatService/StreamUnifiedChat",
            headers={"Authorization": f"Bearer {no_usage_key}"},
            json={"model": "grok-4.7"},
        )
        assert r_nu.status_code == 200, r_nu.text

    _STATE.large_json_tokens.add("HEALTHY-FAILOVER")
    capped_key = (
        await async_client.post(
            "/api/api-keys/",
            json={
                "name": "large-json-cap",
                "limits": [{"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 10}],
            },
        )
    ).json()["key"]
    r_big_1 = await async_client.post(
        "/grok-cli/v1/responses",
        headers={"Authorization": f"Bearer {capped_key}"},
        json={"model": "grok-4.7", "input": "big response"},
    )
    assert r_big_1.status_code == 200
    r_big_2 = await async_client.post(
        "/grok-cli/v1/responses",
        headers={"Authorization": f"Bearer {capped_key}"},
        json={"model": "grok-4.7", "input": "must be capped"},
    )
    assert r_big_2.status_code == 429
