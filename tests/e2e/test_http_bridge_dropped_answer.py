from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from aiohttp import web
from websockets.asyncio.client import connect

from tests.e2e.test_http_bridge_receipts import _MODEL, _answer, _bridge_fixture, _call, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


def _says(text: str) -> dict:
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


def _thinks(number: int) -> dict:
    return {"type": "reasoning", "id": f"rs_{number}", "summary": [], "encrypted_content": f"gAAAA{number}" * 8}


_START = [_says("one"), _says("two")]
_STEER = _says("steered")
_A, _B, _C = _call("a", "date"), _call("b", "ls"), _call("c", "pwd")
_PATCH = {"type": "custom_tool_call", "call_id": "patch", "name": "apply_patch", "input": "*** Begin Patch"}
_PATCHED = {"type": "custom_tool_call_output", "call_id": "patch", "output": "ok"}
_NEXT = [_thinks(2), _C, _answer("c")]

_FIRST_ANSWERS = {
    "answer dropped": ([_thinks(1), _A], [_STEER], False),
    "one of two calls dropped": ([_A, _B], [_A, _answer("a"), _STEER], False),
    "only the thinking kept": ([_thinks(1), _PATCH], [_thinks(1), _STEER], False),
    "custom call dropped": ([_A, _PATCH], [_A, _answer("a"), _STEER], False),
    "answer kept": ([_thinks(1), _A, _PATCH], [_thinks(1), _A, _PATCH, _answer("a"), _PATCHED], True),
    "answer kept and steered": ([_thinks(1), _A], [_thinks(1), _A, _answer("a"), _STEER], True),
}


def _sent_whole(items: list[dict]) -> int:
    return len([item for item in items if item.get("type") != "reasoning"])


@pytest.mark.parametrize(("over", "reconnects"), [("http", False), ("http", True), ("websocket", False)])
async def test_a_turn_only_continues_an_answer_the_client_kept(tmp_path: Path, over: str, reconnects: bool) -> None:
    received: dict[str, list[tuple[bool, int]]] = {}
    open_calls: dict[str, set[str]] = {}

    async def provider(upstream: web.WebSocketResponse, request: dict) -> None:
        name = request["instructions"]
        previous = request.get("previous_response_id")
        items = request["input"]
        received.setdefault(name, []).append((previous is not None, len(items)))
        turn = len(received[name])
        calls = {item["call_id"] for item in items if item.get("type", "").endswith("_call")}
        answers = {item["call_id"] for item in items if item.get("type", "").endswith("_output")}
        missing = (calls | open_calls.get(previous or "", set())) - answers
        if missing:
            message = f"No tool output found for function call call_{min(missing)}."
            error = {"type": "invalid_request_error", "param": "input", "message": message}
            await upstream.send_json({"type": "error", "status": 400, "error": error})
            return
        response_id = f"resp_{name.replace(' ', '_')}_{turn}"
        output = {1: _FIRST_ANSWERS[name][0], 2: _NEXT[:2]}.get(turn, [])
        open_calls[response_id] = {item["call_id"] for item in output if "call_id" in item}
        await _event(upstream, response_id, "in_progress")
        for index, item in enumerate(output):
            await upstream.send_json(
                {
                    "type": "response.output_item.done",
                    "response_id": response_id,
                    "output_index": index,
                    "item": item,
                }
            )
        await _event(upstream, response_id, "completed")
        if reconnects and turn == 1:
            await asyncio.sleep(0.3)
            await upstream.close(code=1000)

    async def converse(client: httpx.AsyncClient, name: str, turns: list[list[dict]]) -> None:
        headers = {"session_id": name, "User-Agent": "codex_cli_rs/0.101.0"}
        body = {"model": _MODEL, "instructions": name, "stream": True, "store": False}
        if over == "http":
            for items in turns:
                url = "/backend-api/codex/responses"
                response = await client.post(url, headers=headers, json={**body, "input": items})
                assert "event: response.completed" in response.text, (name, received[name])
                if reconnects:
                    await asyncio.sleep(0.6)
            return
        url = str(client.base_url.join("/backend-api/codex/responses")).replace("http", "ws", 1)
        async with connect(url, additional_headers=headers, proxy=None) as socket:
            for items in turns:
                await socket.send(json.dumps({"type": "response.create", **body, "input": items}))
                async with asyncio.timeout(10):
                    while (event := json.loads(await socket.recv()))["type"] != "response.completed":
                        assert event["type"] not in {"error", "response.failed"}, (name, received[name], event)

    async with _bridge_fixture(tmp_path, provider) as (client, _):
        for name, (_, added, _) in _FIRST_ANSWERS.items():
            second = [*_START, *added]
            await converse(client, name, [_START, second, [*second, *_NEXT]])

    for name, (_, added, kept) in _FIRST_ANSWERS.items():
        continues = kept and not reconnects
        expected = (True, len(added)) if continues else (False, _sent_whole([*_START, *added]))
        assert received[name][1:] == [expected, (True, len(_NEXT))], name
