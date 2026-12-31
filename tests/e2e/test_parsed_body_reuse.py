from __future__ import annotations

import asyncio
import dataclasses
import json
import time

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import StreamingResponse

from app.core.context_parts.capture import context_parts_state, measured_parts, wrap_receive
from app.core.context_parts.measure import MAX_BODY_BYTES, measure
from app.core.model_aliases import Aliases
from app.core.parsed_body import _SCOPE_KEY, ParsedBodyRoute

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


class _CaptureMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        wrapped, token = wrap_receive(scope, receive)
        try:
            await self.app(scope, wrapped, send)
        finally:
            if token is not None:
                context_parts_state.reset(token)


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/v1/messages",
            {
                "model": "claude-sonnet-4-5",
                "system": [{"type": "text", "text": "system prompt"}],
                "tools": [{"name": "bash", "input_schema": {"type": "object"}}],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "hello"},
                            {"type": "tool_result", "tool_use_id": "t1", "content": "R" * 4096},
                            {"type": "image", "source": {"type": "base64", "data": "abc"}},
                        ],
                    }
                ],
            },
        ),
        (
            "/v1/ccgpt/messages",
            {
                "model": "claude-sonnet-4-5",
                "system": "plain system",
                "messages": [{"role": "user", "content": "hi there"}],
            },
        ),
        (
            "/v1/responses",
            {
                "model": "gpt-5.2",
                "instructions": "be concise",
                "tools": [{"type": "function", "name": "run"}],
                "input": [
                    {"role": "developer", "content": "dev note"},
                    {"role": "user", "content": [{"type": "input_text", "text": "question"}]},
                    {"type": "function_call_output", "call_id": "c1", "output": "O" * 8192},
                ],
            },
        ),
        (
            "/backend-api/codex/responses",
            {
                "model": "gpt-5.2",
                "instructions": "codex",
                "input": [
                    {"role": "user", "content": [{"type": "input_image", "image_url": "https://example.test/a.png"}]},
                    {"type": "custom_call_output", "output": "Z" * 2048},
                ],
            },
        ),
        (
            "/v1/chat/completions",
            {
                "model": "gpt-5.2",
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "prompt"},
                    {"role": "tool", "content": "T" * 3072},
                ],
            },
        ),
    ],
)
async def test_measured_parts_matches_raw_bytes_even_when_handler_mutates_payload(path: str, payload: dict):
    router = APIRouter(route_class=ParsedBodyRoute)

    async def handle(request: Request):
        body = await request.json()
        if "messages" in body:
            body["messages"].clear()
        if "input" in body:
            body["input"].clear()
        body["tools"] = []
        body["system"] = "mutated"
        body["instructions"] = "mutated"
        captured = await measured_parts()
        assert captured is not None
        return {
            "body_bytes": captured.body_bytes,
            "parts": dataclasses.asdict(captured.parts) if captured.parts is not None else None,
        }

    handle.__module__ = "app.modules.proxy.test_route"
    router.add_api_route(path, handle, methods=["POST"])
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(_CaptureMiddleware)
    app.add_middleware(Aliases)

    raw = json.dumps(payload).encode("utf-8")
    expected = measure(path, raw)
    assert expected is not None

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        resp = await client.post(path, content=raw, headers={"content-type": "application/json"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["body_bytes"] == len(raw)
    assert data["parts"] == dataclasses.asdict(expected)


async def test_deeply_nested_body_returns_none_without_raising_recursion_error():
    depth = 100_000
    raw = (b"[" * depth) + b"1" + (b"]" * depth)
    with pytest.raises(RecursionError):
        json.loads(raw)
    assert measure("/v1/messages", raw) is None

    router = APIRouter(route_class=ParsedBodyRoute)

    async def handle(request: Request):
        await request.body()
        captured = await measured_parts()
        assert captured is not None
        return {"body_bytes": captured.body_bytes, "parts": captured.parts}

    handle.__module__ = "app.modules.proxy.test_route"
    router.add_api_route("/v1/messages", handle, methods=["POST"])
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(_CaptureMiddleware)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        resp = await client.post("/v1/messages", content=raw, headers={"content-type": "application/json"})

    assert resp.status_code == 200
    assert resp.json() == {"body_bytes": len(raw), "parts": None}


async def test_large_body_measurement_does_not_stall_event_loop():
    router = APIRouter(route_class=ParsedBodyRoute)

    async def handle(request: Request):
        await request.body()
        captured = await measured_parts()
        assert captured is not None and captured.parts is not None
        return {"tool_result_chars": captured.parts.tool_result_chars}

    handle.__module__ = "app.modules.proxy.test_route"
    router.add_api_route("/v1/messages", handle, methods=["POST"])
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(_CaptureMiddleware)

    payload = {
        "model": "claude-sonnet-4-5",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": f"t{i}", "content": [1, 2, 3, "a", "b", "c", True, None]}
                    for i in range(42000)
                ],
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")
    assert 3_000_000 < len(raw) < MAX_BODY_BYTES

    async def measure_max_tick_gap(work):
        max_gap_ms = 0.0
        done = asyncio.Event()

        async def ticker():
            nonlocal max_gap_ms
            prev = time.perf_counter()
            while not done.is_set():
                await asyncio.sleep(0.002)
                now = time.perf_counter()
                gap = (now - prev) * 1000
                if gap > max_gap_ms:
                    max_gap_ms = gap
                prev = now

        tick_task = asyncio.create_task(ticker())
        await asyncio.sleep(0.004)
        try:
            result = await work()
        finally:
            done.set()
            await tick_task
        return result, max_gap_ms

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        resp, off_loop_gap_ms = await measure_max_tick_gap(
            lambda: client.post("/v1/messages", content=raw, headers={"content-type": "application/json"})
        )

    assert resp.status_code == 200
    assert resp.json()["tool_result_chars"] > 0

    async def run_on_loop():
        return measure("/v1/messages", raw)

    on_loop_result, on_loop_gap_ms = await measure_max_tick_gap(run_on_loop)
    assert on_loop_result is not None
    assert on_loop_gap_ms > 20.0
    assert off_loop_gap_ms < on_loop_gap_ms * 0.5


async def test_open_streams_do_not_retain_request_body_in_scope_or_state():
    router = APIRouter(route_class=ParsedBodyRoute)
    release = asyncio.Event()
    opened = 0
    all_open = asyncio.Event()
    stream_count = 12
    retained_issues: list[str] = []

    async def stream_handler(request: Request):
        nonlocal opened
        await request.json()
        state = context_parts_state.get()
        if _SCOPE_KEY in request.scope:
            retained_issues.append("scope_key_retained")
        if state is None or state.chunks:
            retained_issues.append("chunks_retained")

        async def gen():
            nonlocal opened
            opened += 1
            if opened == stream_count:
                all_open.set()
            await release.wait()
            yield b"data: ok\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    stream_handler.__module__ = "app.modules.proxy.test_route"
    router.add_api_route("/v1/responses", stream_handler, methods=["POST"])
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(_CaptureMiddleware)
    app.add_middleware(Aliases)

    raw = json.dumps(
        {"model": "gpt-5.2", "input": [{"type": "function_call_output", "output": "B" * 200_000}]}
    ).encode("utf-8")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        tasks = [
            asyncio.create_task(
                client.post("/v1/responses", content=raw, headers={"content-type": "application/json"})
            )
            for _ in range(stream_count)
        ]
        await asyncio.wait_for(all_open.wait(), timeout=5.0)
        release.set()
        responses = await asyncio.gather(*tasks)

    assert all(r.status_code == 200 for r in responses)
    assert retained_issues == []


async def test_route_cache_detects_route_added_after_first_request():
    app = FastAPI()
    app.add_middleware(Aliases)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        before = await client.post("/v1/dynamic", json={"model": "gpt-5.2"})
        assert before.status_code == 404

        router = APIRouter(route_class=ParsedBodyRoute)

        async def dynamic(request: Request):
            return await request.json()

        dynamic.__module__ = "app.modules.proxy.dynamic_route"
        router.add_api_route("/v1/dynamic", dynamic, methods=["POST"])
        app.include_router(router)

        after = await client.post("/v1/dynamic", json={"model": "gpt-5.2"})
        assert after.status_code == 200
        assert after.json() == {"model": "gpt-5.2"}
