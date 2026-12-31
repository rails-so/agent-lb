from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from aiohttp import WSMsgType, web

from tests.e2e.bridge_fixture import _MODEL, _bridge_server, _event, _import_account

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_BODY = {"model": _MODEL, "input": "synthetic", "stream": True, "store": False}


class _Provider:
    """Leave the first connections unanswered. Acknowledge the first close only when the test allows it."""

    def __init__(self, unanswered: int) -> None:
        self.unanswered = unanswered
        self.sockets: list[web.WebSocketResponse] = []
        self.closed: list[asyncio.Event] = []
        self.closing = asyncio.Event()
        self.acknowledge = asyncio.Event()

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(autoclose=False)
        await ws.prepare(request)
        closed = asyncio.Event()
        self.sockets.append(ws)
        self.closed.append(closed)
        number = len(self.sockets)
        try:
            async for message in ws:
                if message.type == WSMsgType.TEXT and number > self.unanswered:
                    await _event(ws, f"resp_{number}", "in_progress")
                    await _event(ws, f"resp_{number}", "completed")
            if number == 1:
                self.closing.set()
                await self.acknowledge.wait()
        finally:
            closed.set()
        return ws


def _request(client, session: str):
    headers = {"session_id": session, "User-Agent": "codex_cli_rs/0.101.0"}
    return client.stream("POST", "/backend-api/codex/responses", headers=headers, json=_BODY, timeout=20)


@pytest.mark.parametrize("disconnects", [True, False])
async def test_failover_leaves_no_unused_socket_or_lease(tmp_path: Path, disconnects: bool) -> None:
    provider = _Provider(unanswered=2 if disconnects else 1)
    limit = {"AGENT_LB_PROXY_ACCOUNT_STREAM_LIMIT": "1"}
    async with _bridge_server(tmp_path, handler=provider.handler, env=limit) as (client, _, _):
        await _import_account(client, "second")
        async with asyncio.timeout(20), _request(client, "interrupted") as response:
            await provider.closing.wait()
            if not disconnects:
                assert b"response.completed" in await response.aread()
        if disconnects:
            async with asyncio.timeout(5):
                while len(provider.closed) > 1 and not provider.closed[1].is_set():
                    await asyncio.sleep(0.05)
        provider.acknowledge.set()
        for session in ("next", "last")[not disconnects :]:
            async with _request(client, session) as response:
                assert b"response.completed" in await response.aread()
        assert len(provider.sockets) == (4 if disconnects else 3)
