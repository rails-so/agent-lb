from __future__ import annotations

import asyncio
import json
import threading
import time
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


class SpendCapGrokState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.mode: str = "ok"
        self.delay_seconds: float = 0.0
        self.next_json: dict[str, Any] | None = None
        self.slow_stream_release = threading.Event()


CAP_STATE = SpendCapGrokState()


class SpendCapGrokHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length).decode()) if length else {}
        with CAP_STATE.lock:
            CAP_STATE.requests.append((self.path, payload))
            mode = CAP_STATE.mode
            delay = CAP_STATE.delay_seconds
            custom_json = CAP_STATE.next_json
            CAP_STATE.next_json = None

        if delay > 0:
            time.sleep(delay)

        if mode == "bad_request":
            raw = json.dumps({"error": {"message": "bad prompt", "type": "invalid_request_error"}}).encode()
            self.send_response(400)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if mode == "missing_usage":
            body = {
                "id": "chatcmpl-no-usage",
                "object": "chat.completion",
                "model": payload.get("model", "grok-4.7"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            }
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if mode == "empty_sse":
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", "0")
            self.end_headers()
            return

        if mode == "broken_sse":
            partial = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: {"partial":'
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(partial) + 500))
            self.end_headers()
            self.wfile.write(partial)
            self.wfile.flush()
            self.close_connection = True
            return

        if mode == "slow_sse":
            first_event = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(first_event) + 128))
            self.end_headers()
            try:
                self.wfile.write(first_event)
                self.wfile.flush()
                CAP_STATE.slow_stream_release.wait(timeout=2.0)
            except OSError:
                pass
            self.close_connection = True
            return

        if custom_json is not None:
            body = custom_json
        elif self.path == "/v1/responses":
            body = {
                "id": "resp-ok",
                "object": "response",
                "model": payload.get("model", "grok-4.7"),
                "status": "completed",
                "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
                ],
                "usage": {"input_tokens": 5_000, "output_tokens": 5_000, "total_tokens": 10_000},
            }
        else:
            body = {
                "id": "chatcmpl-ok",
                "object": "chat.completion",
                "model": payload.get("model", "grok-4.7"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5_000, "completion_tokens": 5_000, "total_tokens": 10_000},
            }
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest_asyncio.fixture(name="cap_grok")
async def cap_grok_server(monkeypatch):
    CAP_STATE.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), SpendCapGrokHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENT_LB_GROK_UPSTREAM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    get_settings.cache_clear()
    yield CAP_STATE
    CAP_STATE.slow_stream_release.set()
    server.shutdown()
    monkeypatch.undo()
    get_settings.cache_clear()


async def _add_grok_account(account_id: str = "grok-cap-1") -> None:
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


async def test_grok_30_cent_cap_refuses_overrun_and_sizes_omitted_output_limit(async_client, cap_grok):
    await _add_grok_account()
    key_id, token = await _create_capped_key("cap-30c", 300_000)
    headers = {"Authorization": f"Bearer {token}"}

    over_chat = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "messages": [{"role": "user", "content": "hi"}],
            "max_completion_tokens": 50_000,
            "stream": False,
        },
    )
    over_responses = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={
            "model": "grok-4.7",
            "input": "hi",
            "max_output_tokens": 50_000,
            "stream": False,
        },
    )
    assert over_chat.status_code == 429
    assert over_responses.status_code == 429
    assert len(cap_grok.requests) == 0
    assert await _limit_current_value(key_id) == 0

    cap_grok.next_json = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "grok-4.7",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10_000, "completion_tokens": 12_000, "total_tokens": 22_000},
    }
    first = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        },
    )
    assert first.status_code == 200
    assert cap_grok.requests[0][1]["max_completion_tokens"] == 4096
    assert await _limit_current_value(key_id) == 92_000

    cap_grok.next_json = {
        "id": "resp-2",
        "object": "response",
        "model": "grok-4.7",
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}],
        "usage": {"input_tokens": 5_000, "output_tokens": 20_000, "total_tokens": 25_000},
    }
    second = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={"model": "grok-4.7", "input": "hi", "stream": False},
    )
    assert second.status_code == 200
    injected_limit = cap_grok.requests[1][1]["max_output_tokens"]
    assert 256 <= injected_limit < 4096
    assert await _limit_current_value(key_id) == 222_000
    assert await _limit_current_value(key_id) <= 300_000

    third = await async_client.post(
        "/v1/responses",
        headers=headers,
        json={"model": "grok-4.7", "input": "hi", "stream": False},
    )
    assert third.status_code == 429
    assert len(cap_grok.requests) == 2
    assert await _limit_current_value(key_id) <= 300_000


async def test_grok_ten_concurrent_requests_never_exceed_small_cap(async_client, cap_grok):
    await _add_grok_account()
    key_id, token = await _create_capped_key("cap-concurrent", 250_000)
    headers = {"Authorization": f"Bearer {token}"}
    cap_grok.delay_seconds = 0.08

    async def send_one() -> tuple[int, dict[str, Any]]:
        resp = await async_client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "grok-4.7",
                "reasoning_effort": "low",
                "max_completion_tokens": 1_000,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
            },
        )
        return resp.status_code, resp.json()

    results = await asyncio.gather(*(send_one() for _ in range(10)))
    ok_results = [item for item in results if item[0] == 200]
    denied_results = [item for item in results if item[0] == 429]

    assert 1 <= len(ok_results) <= 4
    assert len(ok_results) + len(denied_results) == 10
    assert all(payload["error"]["code"] == "rate_limit_exceeded" for _, payload in denied_results)
    assert len(cap_grok.requests) == len(ok_results)
    assert await _limit_current_value(key_id) == len(ok_results) * 40_000
    assert await _limit_current_value(key_id) <= 250_000


async def test_grok_missing_usage_broken_stream_and_disconnect_keep_reserved_spent(async_client, cap_grok):
    await _add_grok_account()
    small_payload = {
        "model": "grok-4.7",
        "reasoning_effort": "low",
        "max_completion_tokens": 500,
        "messages": [{"role": "user", "content": "hi"}],
    }

    bad_key_id, bad_token = await _create_capped_key("cap-clean-400", 80_000)
    cap_grok.mode = "bad_request"
    bad_resp = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {bad_token}"},
        json={**small_payload, "stream": False},
    )
    assert bad_resp.status_code == 400
    assert await _limit_current_value(bad_key_id) == 50_000
    assert await _reservation_statuses(bad_key_id) == ["finalized"]

    missing_key_id, missing_token = await _create_capped_key("cap-missing-usage", 80_000)
    cap_grok.mode = "missing_usage"
    missing_resp = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {missing_token}"},
        json={**small_payload, "stream": False},
    )
    assert missing_resp.status_code == 200
    missing_spent = await _limit_current_value(missing_key_id)
    assert 50_000 <= missing_spent <= 80_000
    assert await _reservation_statuses(missing_key_id) == ["failed"]
    follow_missing = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {missing_token}"},
        json={**small_payload, "stream": False},
    )
    assert follow_missing.status_code == 429

    empty_key_id, empty_token = await _create_capped_key("cap-empty-sse", 80_000)
    cap_grok.mode = "empty_sse"
    empty_resp = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {empty_token}"},
        json={**small_payload, "stream": True},
    )
    assert empty_resp.status_code == 200
    empty_spent = await _limit_current_value(empty_key_id)
    assert 50_000 <= empty_spent <= 80_000
    assert await _reservation_statuses(empty_key_id) == ["failed"]
    follow_empty = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {empty_token}"},
        json={**small_payload, "stream": False},
    )
    assert follow_empty.status_code == 429

    broken_key_id, broken_token = await _create_capped_key("cap-broken-sse", 80_000)
    cap_grok.mode = "broken_sse"
    broken_resp = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {broken_token}"},
        json={**small_payload, "stream": True},
    )
    assert broken_resp.status_code == 200
    broken_spent = await _limit_current_value(broken_key_id)
    assert 50_000 <= broken_spent <= 80_000
    assert await _reservation_statuses(broken_key_id) == ["failed"]
    follow_broken = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {broken_token}"},
        json={**small_payload, "stream": False},
    )
    assert follow_broken.status_code == 429

    disc_key_id, disc_token = await _create_capped_key("cap-disconnect", 80_000)
    cap_grok.mode = "slow_sse"
    cap_grok.slow_stream_release.clear()
    async with async_client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {disc_token}"},
        json={**small_payload, "stream": True},
    ) as stream_resp:
        assert stream_resp.status_code == 200
        async for chunk in stream_resp.aiter_bytes():
            if chunk:
                break
    cap_grok.slow_stream_release.set()
    for _ in range(40):
        if await _reservation_statuses(disc_key_id) == ["failed"]:
            break
        await asyncio.sleep(0.05)
    disc_spent = await _limit_current_value(disc_key_id)
    assert 50_000 <= disc_spent <= 80_000
    assert await _reservation_statuses(disc_key_id) == ["failed"]
    follow_disc = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {disc_token}"},
        json={**small_payload, "stream": False},
    )
    assert follow_disc.status_code == 429


async def test_grok_images_long_context_and_previous_response_id_priced_pre_call(async_client, cap_grok):
    await _add_grok_account()

    img_key_id, img_token = await _create_capped_key("cap-images", 100_000)
    img_headers = {"Authorization": f"Bearer {img_token}"}
    b64_payload = "data:image/png;base64," + ("A" * 120_000)
    ten_images = [{"type": "image_url", "image_url": {"url": b64_payload}} for _ in range(10)]
    refused_images = await async_client.post(
        "/v1/chat/completions",
        headers=img_headers,
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "max_completion_tokens": 256,
            "messages": [{"role": "user", "content": ten_images}],
            "stream": False,
        },
    )
    assert refused_images.status_code == 429
    assert len(cap_grok.requests) == 0
    assert await _limit_current_value(img_key_id) == 0

    one_image_ok = await async_client.post(
        "/v1/chat/completions",
        headers=img_headers,
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "max_completion_tokens": 256,
            "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": b64_payload}}]}],
            "stream": False,
        },
    )
    assert one_image_ok.status_code == 200
    assert len(cap_grok.requests) == 1

    _, lc_tight_token = await _create_capped_key("cap-long-tight", 600_000)
    _, lc_ok_token = await _create_capped_key("cap-long-ok", 1_000_000)
    long_prompt = "x" * 200_000
    lc_refused = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {lc_tight_token}"},
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "max_completion_tokens": 256,
            "messages": [{"role": "user", "content": long_prompt}],
            "stream": False,
        },
    )
    assert lc_refused.status_code == 429
    assert len(cap_grok.requests) == 1

    prev_refused = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {lc_tight_token}"},
        json={
            "model": "grok-4.7",
            "previous_response_id": "resp_prev_123",
            "reasoning": {"effort": "low"},
            "max_output_tokens": 256,
            "input": "short follow-up",
            "stream": False,
        },
    )
    assert prev_refused.status_code == 429
    assert len(cap_grok.requests) == 1

    lc_allowed = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {lc_ok_token}"},
        json={
            "model": "grok-4.7",
            "reasoning_effort": "low",
            "max_completion_tokens": 256,
            "messages": [{"role": "user", "content": long_prompt}],
            "stream": False,
        },
    )
    assert lc_allowed.status_code == 200
    assert len(cap_grok.requests) == 2
