from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from aiohttp import web

from tests.e2e.test_http_bridge_receipts import _MODEL, _answer, _bridge_fixture, _call, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_ISSUED = [_call("a", "date"), _call("b", "ls")]


def _says(text: str) -> dict:
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


_NEXT_TURNS = {
    "answer dropped": ([_says("steered")], False),
    "one of two calls dropped": ([_ISSUED[0], _answer("a"), _says("steered")], False),
    "answer kept": ([*_ISSUED, _answer("a"), _answer("b")], True),
    "answer kept and steered": ([*_ISSUED, _answer("a"), _answer("b"), _says("steered")], True),
}


@pytest.mark.parametrize("reconnects", [False, True])
async def test_a_turn_only_continues_an_answer_the_client_kept(tmp_path: Path, reconnects: bool) -> None:
    received: dict[str, list[tuple[bool, int]]] = {}

    async def provider(upstream: web.WebSocketResponse, request: dict) -> None:
        name = request["instructions"]
        previous = request.get("previous_response_id")
        items = request["input"]
        received.setdefault(name, []).append((previous is not None, len(items)))
        calls = {item["call_id"] for item in items if item.get("type") == "function_call"}
        answers = {item["call_id"] for item in items if item.get("type") == "function_call_output"}
        issued = {item["call_id"] for item in _ISSUED} if previous is not None else set()
        missing = (calls | issued) - answers
        if missing:
            message = f"No tool output found for function call call_{min(missing)}."
            error = {"type": "invalid_request_error", "param": "input", "message": message}
            await upstream.send_json({"type": "error", "status": 400, "error": error})
            return
        response_id = f"resp_{name.replace(' ', '_')}_{len(received[name])}"
        await _event(upstream, response_id, "in_progress")
        for index, item in enumerate(_ISSUED if len(received[name]) == 1 else []):
            await upstream.send_json(
                {
                    "type": "response.output_item.done",
                    "response_id": response_id,
                    "output_index": index,
                    "item": item,
                }
            )
        await _event(upstream, response_id, "completed")
        if reconnects and len(received[name]) == 1:
            await asyncio.sleep(0.3)
            await upstream.close(code=1000)

    async def turn(client: httpx.AsyncClient, name: str, items: list[dict]) -> str:
        response = await client.post(
            "/backend-api/codex/responses",
            headers={"session_id": name, "User-Agent": "codex_cli_rs/0.101.0"},
            json={"model": _MODEL, "instructions": name, "input": items, "stream": True, "store": False},
        )
        return response.text

    async with _bridge_fixture(tmp_path, provider) as (client, _):
        for name, (added, _) in _NEXT_TURNS.items():
            first = [_says("one"), _says("two")]
            assert "event: response.completed" in await turn(client, name, first)
            if reconnects:
                await asyncio.sleep(0.6)
            assert "event: response.completed" in await turn(client, name, [*first, *added]), (name, received[name])

    for name, (added, continues) in _NEXT_TURNS.items():
        anchored, count = received[name][-1]
        if not continues and not (reconnects and name.startswith("one of")):
            assert (anchored, count) == (False, 2 + len(added)), name
        elif continues and not reconnects:
            assert anchored, name
