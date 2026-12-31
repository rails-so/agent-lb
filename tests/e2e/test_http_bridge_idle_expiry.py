from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from aiohttp import WSMsgType, web

from tests.e2e.bridge_fixture import _MODEL, _bridge_server, _event, _import_account

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_IDLE = {
    "AGENT_LB_HTTP_RESPONSES_SESSION_BRIDGE_IDLE_TTL_SECONDS": "2",
    "AGENT_LB_HTTP_RESPONSES_SESSION_BRIDGE_CODEX_IDLE_TTL_SECONDS": "2",
}


async def test_idle_sessions_close_without_new_requests(tmp_path: Path) -> None:
    async with _bridge_server(tmp_path, env=_IDLE) as (client, creates, _):

        def ask(session: str):
            headers = {"session_id": session, "User-Agent": "codex_cli_rs/0.101.0"}
            body = {"model": _MODEL, "input": "synthetic", "stream": True, "store": False}
            return client.stream("POST", "/backend-api/codex/responses", headers=headers, json=body, timeout=30)

        async def turn(session: str, deltas: int = 0) -> tuple[web.WebSocketResponse, asyncio.Event]:
            upstream, closed = await asyncio.wait_for(creates.get(), timeout=6)
            await _event(upstream, f"resp_{session}", "in_progress")
            delta = {"type": "response.output_text.delta", "response_id": f"resp_{session}", "delta": "x" * 65536}
            for _ in range(deltas):
                await upstream.send_json(delta)
            return upstream, closed

        async with ask("thinking") as thinking, ask("reading") as reading:
            sockets = {}
            for session, deltas in (("thinking", 0), ("reading", 256)):
                sockets[session] = await turn(session, deltas)
            await _event(sockets["reading"][0], "resp_reading", "completed")
            idle = []
            for number in range(3):
                async with ask(f"idle-{number}") as response:
                    upstream, closed = await turn(f"idle-{number}")
                    await _event(upstream, f"resp_idle-{number}", "completed")
                    assert b"response.completed" in await response.aread()
                idle.append(closed)

            await asyncio.wait_for(asyncio.gather(*(closed.wait() for closed in idle)), timeout=9)
            assert not any(closed.is_set() for _, closed in sockets.values())
            await _event(sockets["thinking"][0], "resp_thinking", "completed")
            assert b"response.completed" in await thinking.aread()
            assert (await reading.aread()).count(b"output_text.delta") >= 256
        await asyncio.wait_for(asyncio.gather(*(closed.wait() for _, closed in sockets.values())), timeout=9)

        async with ask("idle-0") as response:
            upstream, _ = await turn("again")
            await _event(upstream, "resp_again", "completed")
            assert b"response.completed" in await response.aread()


async def test_idle_check_keeps_a_request_that_is_failing_over(tmp_path: Path) -> None:
    connections = 0

    async def provider(request: web.Request) -> web.WebSocketResponse:
        nonlocal connections
        connections += 1
        replacement = connections > 1
        if replacement:
            await asyncio.sleep(6)
        upstream = web.WebSocketResponse()
        await upstream.prepare(request)
        async for message in upstream:
            if message.type == WSMsgType.TEXT and replacement:
                await _event(upstream, "resp_replacement", "in_progress")
                await _event(upstream, "resp_replacement", "completed")
        return upstream

    async with _bridge_server(tmp_path, handler=provider) as (client, _, _):
        await _import_account(client, "second")
        headers = {"session_id": "failover", "User-Agent": "codex_cli_rs/0.101.0"}
        body = {"model": _MODEL, "input": "synthetic", "stream": True, "store": False}
        response = await client.post("/backend-api/codex/responses", headers=headers, json=body, timeout=40)
        assert connections == 2
        assert '"type":"response.completed"' in response.text
