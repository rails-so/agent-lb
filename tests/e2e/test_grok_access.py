from __future__ import annotations

import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import pytest_asyncio

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers.grok import GROK_PROVIDER_NAME
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyCreateData, LimitRuleInput

pytestmark = pytest.mark.asyncio


class AccessGrokState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.next_json: dict[str, Any] | None = None


ACCESS_STATE = AccessGrokState()


class AccessGrokHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length).decode()) if length else {}
        ACCESS_STATE.requests.append((self.path, payload))
        if ACCESS_STATE.next_json is not None:
            body = ACCESS_STATE.next_json
            ACCESS_STATE.next_json = None
        elif self.path == "/v1/responses":
            body = {
                "id": "resp-ok",
                "object": "response",
                "model": payload.get("model", "grok-4.7"),
                "status": "completed",
                "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
                ],
                "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            }
        else:
            body = {
                "id": "chatcmpl-ok",
                "object": "chat.completion",
                "model": payload.get("model", "grok-4.7"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            }
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest_asyncio.fixture(name="access_grok")
async def access_grok_server(monkeypatch):
    ACCESS_STATE.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), AccessGrokHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENT_LB_GROK_UPSTREAM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("AGENT_LB_MODEL_ALIASES", '{"my-grok":"grok-4.7"}')
    get_settings.cache_clear()
    yield ACCESS_STATE
    server.shutdown()
    monkeypatch.undo()
    get_settings.cache_clear()


async def _add_grok_account(account_id: str = "grok-access-1", *, status: AccountStatus = AccountStatus.ACTIVE) -> None:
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
                status=status,
            )
        )
        await session.commit()


async def _create_key(
    *,
    name: str,
    allowed_models: list[str] | None,
    enforced_model: str | None = None,
    limits: list[LimitRuleInput] | None = None,
) -> str:
    async with get_background_session() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        created = await service.create_key(
            ApiKeyCreateData(
                name=name,
                allowed_models=allowed_models,
                enforced_model=enforced_model,
                limits=limits or [],
            )
        )
        return created.key


def _cap(microdollars: int = 5_000_000, model_filter: str | None = None) -> list[LimitRuleInput]:
    return [
        LimitRuleInput(
            limit_type="cost_usd",
            limit_window="daily",
            max_value=microdollars,
            model_filter=model_filter,
        )
    ]


async def test_grok_access_is_deny_by_default_across_routes_aliases_and_enforced_models(async_client, access_grok):
    await _add_grok_account()
    unrestricted = await _create_key(name="unrestricted", allowed_models=None, limits=_cap())
    non_grok = await _create_key(name="non-grok", allowed_models=["gpt-5.4"], limits=_cap())
    enforced_only = await _create_key(
        name="enforced-only",
        allowed_models=None,
        enforced_model="grok-4.7",
        limits=_cap(),
    )
    enforced_alias_only = await _create_key(
        name="enforced-alias-only",
        allowed_models=None,
        enforced_model="my-grok",
        limits=_cap(),
    )
    grok_47 = await _create_key(name="grok-47", allowed_models=["grok-4.7"], limits=_cap())
    grok_47_enforced = await _create_key(
        name="grok-47-enforced",
        allowed_models=["grok-4.7"],
        enforced_model="grok-4.7",
        limits=_cap(),
    )

    denied_cases = [
        (None, "grok-4.7"),
        (None, "grok-4.7-latest"),
        (None, "my-grok"),
        (unrestricted, "grok-4.7"),
        (unrestricted, "grok-4.7-latest"),
        (unrestricted, "my-grok"),
        (non_grok, "grok-4.7"),
        (non_grok, "my-grok"),
        (enforced_only, "gpt-5.4"),
        (enforced_alias_only, "gpt-5.4"),
        (grok_47, "grok-5-beta"),
    ]
    for token, model in denied_cases:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        chat_resp = await async_client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": False},
        )
        responses_resp = await async_client.post(
            "/v1/responses",
            headers=headers,
            json={"model": model, "input": "hi", "stream": False},
        )
        assert chat_resp.status_code == 403, (token, model, chat_resp.text)
        assert responses_resp.status_code == 403, (token, model, responses_resp.text)
        assert chat_resp.json()["error"]["code"] == "model_not_allowed"
        assert responses_resp.json()["error"]["code"] == "model_not_allowed"
    assert len(access_grok.requests) == 0

    for model in ("grok-4.7", "grok-4.7-latest", "my-grok"):
        chat_ok = await async_client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {grok_47}"},
            json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": False},
        )
        resp_ok = await async_client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {grok_47}"},
            json={"model": model, "input": "hi", "stream": False},
        )
        assert chat_ok.status_code == 200, (model, chat_ok.text)
        assert resp_ok.status_code == 200, (model, resp_ok.text)

    enforced_ok = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {grok_47_enforced}"},
        json={"model": "gpt-5.4", "input": "hi", "stream": False},
    )
    assert enforced_ok.status_code == 200
    assert len(access_grok.requests) == 7


async def test_grok_models_catalog_hidden_without_permission_or_connected_account(async_client, access_grok):
    del access_grok
    unrestricted = await _create_key(name="list-unrestricted", allowed_models=None, limits=_cap())
    non_grok = await _create_key(name="list-non-grok", allowed_models=["gpt-5.4"], limits=_cap())
    enforced_only = await _create_key(
        name="list-enforced-only",
        allowed_models=None,
        enforced_model="grok-4.7",
        limits=_cap(),
    )
    grok_47 = await _create_key(name="list-grok-47", allowed_models=["grok-4.7"], limits=_cap())

    async def model_ids(token: str | None) -> set[str]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = await async_client.get("/v1/models", headers=headers)
        assert resp.status_code == 200
        return {item["id"] for item in resp.json()["data"]}

    no_account_ids = await model_ids(grok_47)
    assert not ({"grok-4.7", "grok-5-beta", "my-grok"} & no_account_ids)
    assert (
        await async_client.get("/v1/models/grok-4.7", headers={"Authorization": f"Bearer {grok_47}"})
    ).status_code == 404

    await _add_grok_account("grok-paused", status=AccountStatus.PAUSED)
    paused_ids = await model_ids(grok_47)
    assert not ({"grok-4.7", "grok-5-beta", "my-grok"} & paused_ids)

    await _add_grok_account("grok-active", status=AccountStatus.ACTIVE)
    for token in (None, unrestricted, non_grok, enforced_only):
        ids = await model_ids(token)
        assert not ({"grok-4.7", "grok-5-beta", "my-grok"} & ids)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        assert (await async_client.get("/v1/models/grok-4.7", headers=headers)).status_code == 404

    allowed_ids = await model_ids(grok_47)
    assert "grok-4.7" in allowed_ids
    assert "my-grok" in allowed_ids
    assert "grok-5-beta" not in allowed_ids
    assert (
        await async_client.get("/v1/models/grok-4.7", headers={"Authorization": f"Bearer {grok_47}"})
    ).status_code == 200
    assert (
        await async_client.get("/v1/models/grok-5-beta", headers={"Authorization": f"Bearer {grok_47}"})
    ).status_code == 404


async def test_grok_requires_hard_cost_cap_and_blocks_spend_once_reached(async_client, access_grok):
    await _add_grok_account()
    no_cap = await _create_key(name="grok-no-cap", allowed_models=["grok-4.7"], limits=[])
    token_only = await _create_key(
        name="grok-token-only",
        allowed_models=["grok-4.7"],
        limits=[LimitRuleInput(limit_type="total_tokens", limit_window="daily", max_value=1_000_000)],
    )
    wrong_model_cap = await _create_key(
        name="grok-wrong-cap",
        allowed_models=["grok-4.7"],
        limits=_cap(5_000_000, model_filter="grok-5-beta"),
    )
    for token in (no_cap, token_only, wrong_model_cap):
        headers = {"Authorization": f"Bearer {token}"}
        chat_resp = await async_client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "grok-4.7", "messages": [{"role": "user", "content": "hi"}], "stream": False},
        )
        responses_resp = await async_client.post(
            "/v1/responses",
            headers=headers,
            json={"model": "grok-4.7", "input": "hi", "stream": False},
        )
        assert chat_resp.status_code == 403
        assert responses_resp.status_code == 403
        assert chat_resp.json()["error"]["code"] == "grok_cost_cap_required"
        assert responses_resp.json()["error"]["code"] == "grok_cost_cap_required"
    assert len(access_grok.requests) == 0

    tight_cap_key = await _create_key(
        name="grok-tight-cap",
        allowed_models=["grok-4.7"],
        limits=_cap(300_000, model_filter="grok-4.7"),
    )
    too_large = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tight_cap_key}"},
        json={
            "model": "grok-4.7-latest",
            "messages": [{"role": "user", "content": "hi"}],
            "max_completion_tokens": 60_000,
            "stream": False,
        },
    )
    assert too_large.status_code == 429
    assert too_large.json()["error"]["code"] == "rate_limit_exceeded"
    assert len(access_grok.requests) == 0

    access_grok.next_json = {
        "id": "chatcmpl-within-cap",
        "object": "chat.completion",
        "model": "grok-4.7",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 10_000,
            "completion_tokens": 4_000,
            "total_tokens": 46_000,
            "completion_tokens_details": {"reasoning_tokens": 32_000},
        },
    }
    first = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tight_cap_key}"},
        json={"model": "grok-4.7-latest", "messages": [{"role": "user", "content": "hi"}], "stream": False},
    )
    assert first.status_code == 200
    assert len(access_grok.requests) == 1
    assert access_grok.requests[0][1]["max_completion_tokens"] == 4096

    blocked = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {tight_cap_key}"},
        json={"model": "grok-4.7", "input": "hi again", "stream": False},
    )
    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert error["code"] == "rate_limit_exceeded"
    assert "cost_usd daily limit exceeded" in error["message"]
    assert len(access_grok.requests) == 1
