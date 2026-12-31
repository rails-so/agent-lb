from __future__ import annotations

import json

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
