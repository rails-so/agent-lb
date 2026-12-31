from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import web

from tests.e2e.test_http_bridge_receipts import _MODEL, _bridge_fixture, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_HISTORY = [
    {"role": "user", "content": [{"type": "input_text", "text": "Synthetic é"}]},
    {"type": "reasoning", "summary": [], "encrypted_content": "synthetic-blob"},
    {"type": "function_call", "call_id": "one", "name": "read", "arguments": "{}"},
    {"type": "function_call_output", "call_id": "one", "output": "contents"},
    {"role": "assistant", "content": "Earlier answer"},
    {"role": "user", "content": [{"type": "input_text", "text": "Next"}]},
]
_TOOLS = [
    {"type": "function", "name": "write", "parameters": {"type": "object", "properties": {}}},
    {"type": "function", "name": "read", "parameters": {"type": "object", "properties": {}}},
]
_DELTAS = [
    {"type": "response.output_text.delta", "item_id": "msg", "output_index": 0, "delta": "capacity é"},
    {"type": "response.reasoning_summary_text.delta", "item_id": "rs", "output_index": 1, "delta": "thinking"},
    {"type": "response.function_call_arguments.delta", "item_id": "fc", "output_index": 2, "delta": '{"error":'},
    {"type": "response.unfamiliar.delta", "delta": "kept too"},
    {"type": "response.output_text.delta", "item_id": "msg", "output_index": 0, "delta": " end", "response_id": "r"},
]


async def test_prepared_history_and_plain_deltas_arrive_unchanged(tmp_path: Path) -> None:
    received: list[dict] = []

    async def provider(upstream: web.WebSocketResponse, request: dict) -> None:
        received.append(request)
        response_id = f"resp_{len(received)}"
        await _event(upstream, response_id, "in_progress")
        for delta in _DELTAS:
            await upstream.send_json({**delta, "response_id": response_id} if "response_id" in delta else delta)
        await _event(upstream, response_id, "completed")

    async with _bridge_fixture(tmp_path, provider) as (client, _):
        for session, response_id in (("first", "resp_1"), ("second", "resp_2")):
            response = await client.post(
                "/backend-api/codex/responses",
                headers={"session_id": session, "User-Agent": "codex_cli_rs/0.101.0"},
                json={"model": _MODEL, "instructions": "x", "input": _HISTORY, "tools": _TOOLS, "stream": True},
            )
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
            expected = [{**delta, "response_id": response_id} if "response_id" in delta else delta for delta in _DELTAS]
            assert [event for event in events if event["type"].endswith(".delta")] == expected
            assert events[-1]["type"] == "response.completed"

    assert received[0] == received[1]
    assert [tool["name"] for tool in received[0]["tools"]] == ["read", "write"]
    assistant = {"role": "assistant", "content": [{"type": "output_text", "text": "Earlier answer"}]}
    assert received[0]["input"] == [_HISTORY[0], *_HISTORY[2:4], assistant, _HISTORY[5]]
