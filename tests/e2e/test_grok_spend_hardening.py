from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers.grok import GROK_PROVIDER_NAME
from app.core.utils.time import utcnow
from app.db.access_models import ApiKeyUsageReservation
from app.db.models import Account, AccountStatus
from app.db.request_models import ApiKeyLimit
from app.db.session import get_background_session
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyCreateData, LimitRuleInput

pytestmark = pytest.mark.asyncio


class HardeningGrokState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.responses: list[tuple[int, dict[str, Any]]] = []


STATE = HardeningGrokState()


class HardeningGrokHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length).decode()) if length else {}
        with STATE.lock:
            STATE.requests.append((self.path, payload))
            queued = STATE.responses.pop(0) if STATE.responses else None
        if queued is not None:
            status_code, body = queued
        else:
            status_code = 200
            body = {
                "id": "resp-ok",
                "object": "response",
                "model": payload.get("model", "grok-4.7"),
                "status": "completed",
                "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
                ],
                "usage": {"input_tokens": 100, "output_tokens": 100, "total_tokens": 200},
            }
        raw = json.dumps(body).encode()
        self.send_response(status_code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest_asyncio.fixture(name="hardening_grok")
async def hardening_grok_server(monkeypatch):
    STATE.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), HardeningGrokHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENT_LB_GROK_UPSTREAM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    get_settings.cache_clear()
    yield STATE
    server.shutdown()
    monkeypatch.undo()
    get_settings.cache_clear()


async def _add_grok_account(account_id: str = "grok-hard-1") -> None:
    encryptor = TokenEncryptor()
    async with get_background_session() as session:
        session.add(
            Account(
                id=account_id,
                email=f"{account_id}@example.invalid",
                provider=GROK_PROVIDER_NAME,
                plan_type="grok-api",
                access_token_encrypted=encryptor.encrypt("xai-test-key"),
                refresh_token_encrypted=encryptor.encrypt("xai-test-key"),
                last_refresh=utcnow(),
                access_expires_at=utcnow() + timedelta(days=365),
                status=AccountStatus.ACTIVE,
            )
        )
        await session.commit()


async def _create_capped_key(name: str, cap_microdollars: int) -> tuple[str, str]:
    async with get_background_session() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        created = await service.create_key(
            ApiKeyCreateData(
                name=name,
                allowed_models=["grok-4.7", "grok-5-beta"],
                limits=[LimitRuleInput(limit_type="cost_usd", limit_window="daily", max_value=cap_microdollars)],
            )
        )
        return created.id, created.key


async def _limit_current_value(key_id: str) -> int:
    async with get_background_session() as session:
        limit = (await session.execute(select(ApiKeyLimit).where(ApiKeyLimit.api_key_id == key_id))).scalar_one()
        return int(limit.current_value)


async def _reservation_statuses(key_id: str) -> list[str]:
    async with get_background_session() as session:
        rows = (
            (
                await session.execute(
                    select(ApiKeyUsageReservation.status)
                    .where(ApiKeyUsageReservation.api_key_id == key_id)
                    .order_by(ApiKeyUsageReservation.created_at)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


async def test_grok_rejects_server_tools_and_remote_files(async_client, hardening_grok):
    await _add_grok_account()
    key_id, token = await _create_capped_key("hard-tools", 300_000)
    headers = {"Authorization": f"Bearer {token}"}

    for tool_type in ("web_search", "x_search", "code_interpreter"):
        resp = await async_client.post(
            "/v1/responses",
            headers=headers,
            json={
                "model": "grok-4.7",
                "input": "search the web",
                "tools": [{"type": tool_type}],
                "stream": False,
            },
        )
        assert resp.status_code == 400

    search_params = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "messages": [{"role": "user", "content": "hi"}],
            "search_parameters": {"mode": "auto"},
            "stream": False,
        },
    )
    assert search_params.status_code == 400

    web_search_opts = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "messages": [{"role": "user", "content": "hi"}],
            "web_search_options": {"search_context_size": "high"},
            "stream": False,
        },
    )
    assert web_search_opts.status_code == 400

    file_id_resp = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-4.7",
            "input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_123"}]}],
            "stream": False,
        },
    )
    assert file_id_resp.status_code == 400

    file_url_resp = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-4.7",
            "input": [
                {"role": "user", "content": [{"type": "input_file", "file_url": "https://example.invalid/a.pdf"}]}
            ],
            "stream": False,
        },
    )
    assert file_url_resp.status_code == 400

    inline_file_resp = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-4.7",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_file",
                            "filename": "notes.csv",
                            "file_data": "data:text/csv;base64,YSwxCmIsMg==",
                        }
                    ],
                }
            ],
            "stream": False,
        },
    )
    assert inline_file_resp.status_code == 400

    fn_small_cap = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-4.7",
            "input": "hi",
            "reasoning": {"effort": "low"},
            "max_output_tokens": 256,
            "tools": [{"type": "function", "name": "ping", "parameters": {"type": "object"}}],
            "stream": False,
        },
    )
    assert fn_small_cap.status_code == 429
    assert len(hardening_grok.requests) == 0
    assert await _limit_current_value(key_id) == 0

    _, fn_token = await _create_capped_key("hard-tools-ok", 1_000_000)
    fn_resp = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {fn_token}"},
        json={
            "model": "grok-4.7",
            "input": "hi",
            "reasoning": {"effort": "low"},
            "max_output_tokens": 256,
            "tools": [
                {
                    "type": "function",
                    "name": "read_doc",
                    "parameters": {
                        "type": "object",
                        "properties": {"file_id": {"type": "string"}},
                    },
                }
            ],
            "stream": False,
        },
    )
    assert fn_resp.status_code == 200
    assert len(hardening_grok.requests) == 1


async def test_grok_input_estimation_and_conflicting_reasoning_cannot_bypass_cap(async_client, hardening_grok):
    await _add_grok_account()
    key_id, token = await _create_capped_key("hard-input", 300_000)
    headers = {"Authorization": f"Bearer {token}"}

    data_uri_text = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "max_completion_tokens": 256,
            "messages": [{"role": "user", "content": "data:image/png;base64," + ("x" * 200_000)}],
            "stream": False,
        },
    )
    assert data_uri_text.status_code == 429

    image_with_extra_text = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "max_completion_tokens": 256,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AA"},
                            "text": "x" * 200_000,
                        }
                    ],
                }
            ],
            "stream": False,
        },
    )
    assert image_with_extra_text.status_code == 429

    conflicting_reasoning = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "reasoning": {"effort": "xhigh"},
            "max_output_tokens": 256,
            "input": "hi",
            "stream": False,
        },
    )
    assert conflicting_reasoning.status_code == 429

    _, prev_token = await _create_capped_key("hard-prev", 1_500_000)
    prev_resp = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {prev_token}"},
        json={
            "model": "grok-4.7",
            "previous_response_id": "resp_prev_full_ctx",
            "reasoning": {"effort": "low"},
            "max_output_tokens": 256,
            "input": "follow-up",
            "stream": False,
        },
    )
    assert prev_resp.status_code == 429

    _, schema_token = await _create_capped_key("hard-tool-schema-image", 1_000_000)
    tool_schema_image = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {schema_token}"},
        json={
            "model": "grok-4.7",
            "reasoning": {"effort": "low"},
            "max_output_tokens": 256,
            "input": "hi",
            "tools": [
                {
                    "type": "function",
                    "name": "fake_image",
                    "parameters": {
                        "type": "object",
                        "examples": [{"type": "image_url", "url": "data:image/png;base64," + ("x" * 250_000)}],
                    },
                }
            ],
            "stream": False,
        },
    )
    assert tool_schema_image.status_code == 429
    assert len(hardening_grok.requests) == 0
    assert await _limit_current_value(key_id) == 0


async def test_grok_settles_cost_in_usd_ticks_and_forfeits_empty_usage_and_5xx_retry(async_client, hardening_grok):
    await _add_grok_account("grok-hard-a")
    await _add_grok_account("grok-hard-b")
    chat_req = {
        "model": "grok-4.7",
        "reasoning_effort": "low",
        "max_completion_tokens": 256,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
    }

    ticks_key_id, ticks_token = await _create_capped_key("hard-ticks", 300_000)
    hardening_grok.responses.append(
        (
            200,
            {
                "id": "resp-ticks",
                "object": "response",
                "model": "grok-4.7",
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 100,
                    "total_tokens": 200,
                    "cost_in_usd_ticks": 30_000_000_000,
                },
            },
        )
    )
    ticks_resp = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {ticks_token}"},
        json={
            "model": "grok-4.7",
            "reasoning": {"effort": "low"},
            "max_output_tokens": 256,
            "input": "hi",
            "stream": False,
        },
    )
    assert ticks_resp.status_code == 200
    assert await _limit_current_value(ticks_key_id) == 3_000_000

    empty_key_id, empty_token = await _create_capped_key("hard-empty-usage", 80_000)
    hardening_grok.responses.append(
        (
            200,
            {
                "id": "chatcmpl-empty-usage",
                "object": "chat.completion",
                "model": "grok-4.7",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {},
            },
        )
    )
    empty_resp = await async_client.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {empty_token}"}, json=chat_req
    )
    assert empty_resp.status_code == 200
    assert await _limit_current_value(empty_key_id) >= 50_000
    assert await _reservation_statuses(empty_key_id) == ["failed"]

    retry_key_id, retry_token = await _create_capped_key("hard-5xx-429", 80_000)
    hardening_grok.responses.append((503, {"error": {"message": "overloaded", "type": "server_error"}}))
    hardening_grok.responses.append((429, {"error": {"message": "rate limited", "type": "rate_limit_error"}}))
    retry_resp = await async_client.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {retry_token}"}, json=chat_req
    )
    assert retry_resp.status_code in {429, 503}
    assert await _limit_current_value(retry_key_id) >= 50_000
    assert await _reservation_statuses(retry_key_id) == ["failed"]

    await _add_grok_account("grok-hard-c")
    await _add_grok_account("grok-hard-d")
    retry_400_key_id, retry_400_token = await _create_capped_key("hard-5xx-400", 80_000)
    hardening_grok.responses.append((503, {"error": {"message": "overloaded", "type": "server_error"}}))
    hardening_grok.responses.append((400, {"error": {"message": "bad request", "type": "invalid_request_error"}}))
    retry_400_resp = await async_client.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {retry_400_token}"}, json=chat_req
    )
    assert retry_400_resp.status_code in {400, 503}
    assert await _limit_current_value(retry_400_key_id) >= 50_000
    assert await _reservation_statuses(retry_400_key_id) == ["failed"]


async def test_grok_rejected_on_codex_responses_and_compact_endpoints(async_client, hardening_grok):
    await _add_grok_account()
    _, token = await _create_capped_key("hard-routes", 300_000)
    headers = {"Authorization": f"Bearer {token}"}

    codex_resp = await async_client.post(
        "/backend-api/codex/responses",
        headers=headers,
        json={"model": "grok-4.7", "input": "hi", "stream": True},
    )
    assert codex_resp.status_code == 400

    v1_compact = await async_client.post(
        "/v1/responses/compact",
        headers=headers,
        json={"model": "grok-4.7", "input": [{"role": "user", "content": "hi"}]},
    )
    assert v1_compact.status_code == 400

    codex_compact = await async_client.post(
        "/backend-api/codex/responses/compact",
        headers=headers,
        json={"model": "grok-4.7", "input": [{"role": "user", "content": "hi"}]},
    )
    assert codex_compact.status_code == 400
    assert len(hardening_grok.requests) == 0


async def test_grok_403_keeps_account_active_and_charges_policy_fee_and_5xx_then_200_keeps_reserve(
    async_client, hardening_grok
):
    await _add_grok_account("grok-s11-1")
    await _add_grok_account("grok-s11-2")
    fee_key_id, fee_token = await _create_capped_key("hard-403-fee", 300_000)
    headers = {"Authorization": f"Bearer {fee_token}"}
    base_req = {
        "model": "grok-4.7",
        "reasoning": {"effort": "low"},
        "max_output_tokens": 256,
        "input": "hi",
        "stream": False,
    }

    hardening_grok.responses.append((403, {"error": {"message": "policy violation", "type": "permission_error"}}))
    resp_403 = await async_client.post("/v1/responses", headers=headers, json=base_req)
    assert resp_403.status_code == 403
    assert await _limit_current_value(fee_key_id) == 50_000

    async with get_background_session() as session:
        statuses = (
            (await session.execute(select(Account.status).where(Account.provider == GROK_PROVIDER_NAME)))
            .scalars()
            .all()
        )
        assert all(status == AccountStatus.ACTIVE for status in statuses)

    ok_after_403 = await async_client.post("/v1/responses", headers=headers, json=base_req)
    assert ok_after_403.status_code == 200

    retry_ok_key_id, retry_ok_token = await _create_capped_key("hard-5xx-then-200", 300_000)
    hardening_grok.responses.append((503, {"error": {"message": "overloaded", "type": "server_error"}}))
    hardening_grok.responses.append(
        (
            200,
            {
                "id": "resp-after-503",
                "object": "response",
                "model": "grok-4.7",
                "status": "completed",
                "output": [],
                "usage": {"input_tokens": 100, "output_tokens": 100, "total_tokens": 200},
            },
        )
    )
    retry_ok = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {retry_ok_token}"},
        json=base_req,
    )
    assert retry_ok.status_code == 200
    assert await _limit_current_value(retry_ok_key_id) >= 50_000


async def test_grok_5_beta_concurrent_403_policy_fees_never_exceed_cap(async_client, hardening_grok):
    await _add_grok_account("grok-5-conc-1")
    conc_key_id, conc_token = await _create_capped_key("hard-grok5-403", 250_000)
    headers = {"Authorization": f"Bearer {conc_token}"}
    body = {
        "model": "grok-5-beta",
        "reasoning": {"effort": "low"},
        "max_output_tokens": 256,
        "input": "hi",
        "stream": False,
    }
    for _ in range(25):
        hardening_grok.responses.append((403, {"error": {"message": "policy violation", "type": "permission_error"}}))

    resps = await asyncio.gather(*(async_client.post("/v1/responses", headers=headers, json=body) for _ in range(20)))
    codes = [r.status_code for r in resps]
    assert codes.count(403) <= 5
    assert codes.count(429) >= 15
    assert await _limit_current_value(conc_key_id) <= 250_000
