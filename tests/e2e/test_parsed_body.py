from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import httpx
import pytest
from fastapi import APIRouter, Body, FastAPI, Request

from app.core.claim_code_mask import mask_tool_result
from app.core.model_payloads import rewrite_models
from app.core.parsed_body import ParsedBodyRoute, hand_over_parsed_body

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


class _Hand:
    def __init__(self, app, raw=None, value=None) -> None:
        self.app, self.raw, self.value = app, raw, value

    async def __call__(self, scope, receive, send):
        if self.raw is not None:
            hand_over_parsed_body(scope, self.raw, self.value)
        await self.app(scope, receive, send)


def _app() -> FastAPI:
    inner = APIRouter(route_class=ParsedBodyRoute)

    @inner.post("/echo")
    async def echo(request: Request, payload: dict = Body(...)):
        return {"payload": payload, "again": await request.json(), "raw": (await request.body()).decode()}

    outer = APIRouter(prefix="/v1")
    outer.include_router(inner)
    app = FastAPI()
    app.include_router(outer)
    return app


async def _post(app, raw: bytes) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        return await client.post("/v1/echo", content=raw, headers={"content-type": "application/json"})


async def test_a_route_takes_the_parsed_body_only_for_the_very_same_bytes():
    raw = b'{"model":"m","n":1}'
    same = await _post(_Hand(_app(), raw, {"model": "m", "n": "handed over"}), raw)
    assert same.json()["payload"] == same.json()["again"] == {"model": "m", "n": "handed over"}
    assert same.json()["raw"] == raw.decode()

    other = await _post(_Hand(_app(), b'{"model":"x"}', {"model": "x"}), raw)
    assert other.json()["payload"] == {"model": "m", "n": 1}
    assert (await _post(_app(), raw)).json()["payload"] == {"model": "m", "n": 1}
    assert (await _post(_Hand(_app(), raw, {}), b'{"model"')).status_code == 422


@pytest.mark.parametrize(
    "raw",
    [
        b'{"model":"old","model":"old","text":"\\ud83d\\ude00 \xc3\xa9","n":1.50,"x":null}',
        b'{"model":"new","big":123456789012345678901234567890,"nested":{"model":"old"}}',
        b'{"nomodel":true}',
        b'["model"]',
    ],
)
async def test_the_parsed_body_equals_what_the_forwarded_bytes_say(raw):
    handed = []
    sent = rewrite_models(
        raw, b"application/json", {"old": "new", "new": "new"}.__getitem__, lambda *pair: handed.append(pair)
    )
    assert handed == [(sent, json.loads(sent))]


async def test_codes_in_tool_results_are_still_masked_at_any_depth():
    code = "rac_" + "a1" * 12
    item = {"type": "function_call_output", "output": [{"text": f"see {code}!"}, "plain", 3]}
    assert mask_tool_result(item)["output"] == [{"text": "see rac_***!"}, "plain", 3]
    clean = {"type": "function_call_output", "output": "nothing here"}
    assert mask_tool_result(clean) is clean


_POLICY_SCRIPT = """
import asyncio, json, random
import httpx
from fastapi import APIRouter, Body, FastAPI, Request
from app.core.model_aliases import Aliases
from app.core.parsed_body import ParsedBodyRoute

router = APIRouter(route_class=ParsedBodyRoute)

async def echo(request: Request, payload: dict = Body(...)):
    await asyncio.sleep(random.random() / 50)
    assert json.loads(await request.body()) == payload == await request.json()
    return payload

echo.__module__ = "app.modules.proxy.response_routes"
router.add_api_route("/v1/responses", echo, methods=["POST"])
app = FastAPI()
app.include_router(router)
app.add_middleware(Aliases)

async def main():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        async def one(number):
            model = ("old", "kept", "blocked", "blocked-alias")[number % 4]
            sent = {"model": model, "input": [{"n": number, "model": "blocked"}] * (1 + number % 7)}
            raw = json.dumps(sent, indent=number % 3 or None)
            answer = await client.post("/v1/responses", content=raw, headers={"content-type": "application/json"})
            if number % 4 > 1:
                assert answer.status_code == 400 and answer.json()["error"]["code"] == "model_not_allowed", answer.text
            else:
                assert answer.status_code == 200, answer.text
                assert answer.json() == {**sent, "model": {"old": "new", "kept": "kept"}[model]}
        await asyncio.gather(*(one(number) for number in range(400)))
        hidden = b'{"model":"kept","model":"blocked","input":[]}'
        answer = await client.post("/v1/responses", content=hidden, headers={"content-type": "application/json"})
        assert answer.status_code == 400
    print("held")

asyncio.run(main())
"""


async def test_blocked_models_stay_blocked_and_overlapping_conversations_never_mix(tmp_path):
    env = {
        **os.environ,
        "AGENT_LB_DATA_DIR": str(tmp_path),
        "AGENT_LB_MODEL_ALIASES": '{"old":"new","blocked-alias":"blocked"}',
        "AGENT_LB_EXCLUDED_MODEL_PATTERNS": '["blocked"]',
    }
    run = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", _POLICY_SCRIPT], env=env, capture_output=True, text=True, timeout=60
    )
    assert run.stdout.strip() == "held", run.stderr[-2000:]
