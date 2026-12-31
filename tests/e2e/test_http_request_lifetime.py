from __future__ import annotations

import asyncio
import gzip
import json
import os
import signal
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.e2e.bridge_fixture import _MODEL, _bridge_server, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_SIZE = 1024 * 1024
_PATHS = {"codex": "/backend-api/codex/responses", "claude": "/v1/ccgpt/messages"}


def _body(api: str) -> bytes:
    messages = [{"role": "user", "content": "x" * _SIZE}]
    if api == "codex":
        body = {"model": _MODEL, "instructions": "", "input": messages, "stream": True, "store": False}
    else:
        body = {"model": "claude-sonnet-4-5", "max_tokens": 1024, "messages": messages, "stream": True}
    return json.dumps(body).encode()


async def _copies(tmp_path: Path, pid: int) -> int:
    """Count the live copies of the request text in the worker."""
    path = tmp_path / "large.json"
    path.unlink(missing_ok=True)
    os.kill(pid, signal.SIGUSR1)
    async with asyncio.timeout(10):
        while not path.exists():
            await asyncio.sleep(0.02)
    return round(sum(size for size, _ in json.loads(path.read_text())) / _SIZE)


def _context_parts(tmp_path: Path) -> list[tuple[int, int, int]]:
    with closing(sqlite3.connect(tmp_path / "store.db")) as db:
        return db.execute("SELECT body_bytes, history_chars, message_count FROM request_context_parts").fetchall()


@pytest.mark.parametrize("encoding", ["plain", "gzip"])
@pytest.mark.parametrize("api", ["codex", "claude"])
async def test_request_keeps_few_copies_of_a_large_body(tmp_path: Path, api: str, encoding: str) -> None:
    received = asyncio.Event()
    start = asyncio.Event()
    finish = asyncio.Event()

    async def provider(upstream, request) -> None:
        received.set()
        await start.wait()
        await _event(upstream, "resp_1", "in_progress")
        await upstream.send_json(
            {"type": "response.output_text.delta", "item_id": "m", "output_index": 0, "delta": "hello"}
        )
        await finish.wait()
        await _event(upstream, "resp_1", "completed")

    data = _body(api)
    headers = {"Content-Type": "application/json", "session_id": "one"}
    if encoding == "gzip":
        data = gzip.compress(data)
        headers["Content-Encoding"] = "gzip"
    held = {}
    async with _bridge_server(tmp_path, provider, worker_module="tests.e2e.memory_worker") as (client, _, pid):
        await _copies(tmp_path, pid)

        async def ask() -> None:
            async with client.stream("POST", _PATHS[api], headers=headers, content=data) as response:
                assert response.status_code == 200, await response.aread()
                async for line in response.aiter_lines():
                    if "hello" in line:
                        held["streaming"] = await _copies(tmp_path, pid)
                        finish.set()

        asking = asyncio.create_task(ask())
        await asyncio.wait({asking, asyncio.create_task(received.wait())}, return_when="FIRST_COMPLETED", timeout=10)
        if asking.done():
            await asking
        held["waiting"] = await _copies(tmp_path, pid)
        start.set()
        async with asyncio.timeout(10):
            await asking
        held["done"] = await _copies(tmp_path, pid)
        async with asyncio.timeout(5):
            while not (parts := _context_parts(tmp_path)):
                await asyncio.sleep(0.05)
    assert held == {"waiting": 3, "streaming": 2, "done": 0}
    item = len('{"role":"user","content":""}') if api == "codex" else 0
    assert parts == [(len(_body(api)), item + _SIZE, 1)]
