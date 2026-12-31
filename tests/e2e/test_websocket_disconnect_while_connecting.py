from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from aiohttp import web
from websockets.asyncio.client import connect

from tests.e2e.bridge_fixture import _MODEL, _bridge_server, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


def _create(text: str, model: str = _MODEL) -> str:
    return json.dumps({"type": "response.create", "model": model, "input": text, "stream": True, "store": False})


class _Provider:
    """Hold every handshake until the test releases it, then answer each request."""

    def __init__(self) -> None:
        self.waiting = 0
        self.release = asyncio.Event()
        self.requests: list[str] = []
        self.refuse = False

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        self.waiting += 1
        try:
            await self.release.wait()
        finally:
            self.waiting -= 1
        if self.refuse:
            error = {"type": "rate_limit_exceeded", "message": "synthetic", "resets_in_seconds": 1}
            return web.json_response({"error": error}, status=429)
        await ws.prepare(request)
        async for message in ws:
            self.requests.append(message.json()["input"][0]["content"][0]["text"])
            for status in ("in_progress", "completed"):
                await _event(ws, f"resp_{len(self.requests)}", status)
        return ws


async def _until(condition, seconds: float = 6) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


async def _completed(ws) -> None:
    async with asyncio.timeout(8):
        while json.loads(await ws.recv())["type"] != "response.completed":
            pass


def _query(tmp_path: Path, query: str) -> list[tuple]:
    with closing(sqlite3.connect(tmp_path / "store.db")) as db:
        return db.execute(query).fetchall()


def _open_reservations(tmp_path: Path) -> int:
    return _query(tmp_path, "SELECT count(*) FROM api_key_usage_reservations WHERE status = 'reserved'")[0][0]


async def test_abandoned_requests_never_reach_the_provider(tmp_path: Path) -> None:
    provider = _Provider()
    limit = {"AGENT_LB_PROXY_ACCOUNT_STREAM_LIMIT": "8"}
    async with _bridge_server(tmp_path, handler=provider.handler, env=limit) as (client, _, _):
        key = (await client.post("/api/api-keys/", json={"name": "abandoned"})).raise_for_status().json()["key"]
        url = f"ws://127.0.0.1:{client.base_url.port}/backend-api/codex/responses"

        def open_client(number: int):
            headers = {"session_id": f"abandoned-{number}", "Authorization": f"Bearer {key}"}
            return connect(url, additional_headers=headers, proxy=None)

        clients = [await open_client(n) for n in range(8)]
        for ws in clients:
            await ws.send(_create("abandoned"))
        await _until(lambda: provider.waiting == 8)
        assert _open_reservations(tmp_path) == 8
        for ws in clients:
            await ws.close()
        await _until(lambda: _open_reservations(tmp_path) == 0)
        logged = "SELECT status, error_code FROM request_logs"
        await _until(lambda: _query(tmp_path, logged) == [("canceled", "client_disconnected")] * 8)
        provider.release.set()
        await _until(lambda: provider.waiting == 0)
        await asyncio.sleep(0.5)
        assert provider.requests == []

        provider.release.clear()
        waiting = [await open_client(n) for n in range(8, 16)]
        for ws in waiting:
            await ws.send(_create("first"))
        await _until(lambda: provider.waiting == 8)
        for ws in waiting:
            await ws.send(_create("sent while connecting"))
        provider.release.set()
        for ws in waiting:
            await _completed(ws)
            await _completed(ws)
            await ws.close()
        assert sorted(provider.requests) == ["first"] * 8 + ["sent while connecting"] * 8


async def test_disconnect_during_a_refused_connection_releases_the_account(tmp_path: Path) -> None:
    provider = _Provider()
    provider.refuse = True
    limit = {"AGENT_LB_PROXY_ACCOUNT_STREAM_LIMIT": "1"}
    async with _bridge_server(tmp_path, handler=provider.handler, env=limit) as (client, _, _):
        url = f"ws://127.0.0.1:{client.base_url.port}/backend-api/codex/responses"
        async with connect(url, proxy=None) as ws:
            await ws.send(_create("refused"))
            await _until(lambda: provider.waiting == 1)
            with closing(sqlite3.connect(tmp_path / "store.db", isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                provider.release.set()
                await _until(lambda: provider.waiting == 0)
                await asyncio.sleep(0.5)
                await ws.close()
                await asyncio.sleep(0.5)
                db.execute("ROLLBACK")
        await _until(lambda: _query(tmp_path, "SELECT error_code FROM request_logs") == [("client_disconnected",)])
        provider.refuse = False
        await asyncio.sleep(2)
        async with connect(url, proxy=None) as ws:
            await ws.send(_create("next"))
            await _completed(ws)
        assert provider.requests == ["next"]


async def test_a_request_read_ahead_does_not_change_the_current_one(tmp_path: Path) -> None:
    provider = _Provider()
    env = {"AGENT_LB_MODEL_ALIASES": json.dumps({"first-alias": _MODEL, "second-alias": _MODEL})}
    async with _bridge_server(tmp_path, handler=provider.handler, env=env) as (client, _, _):
        url = f"ws://127.0.0.1:{client.base_url.port}/backend-api/codex/responses"
        async with connect(url, proxy=None) as ws:
            await ws.send(_create("work in /jobs/seat-one now", "first-alias"))
            await _until(lambda: provider.waiting == 1)
            await ws.send(_create("work in /jobs/seat-two now", "second-alias"))
            await asyncio.sleep(0.2)
            provider.release.set()
            await _completed(ws)
            await _completed(ws)
        logged = "SELECT requested_model_alias, job_id FROM request_logs ORDER BY id"
        await _until(lambda: len(_query(tmp_path, logged)) == 2)
        assert _query(tmp_path, logged)[0] == ("first-alias", "seat-one")
