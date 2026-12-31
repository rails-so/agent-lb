from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.e2e.bridge_fixture import _MODEL, _bridge_server, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_OPEN_RESERVATIONS = "SELECT count(*) FROM api_key_usage_reservations WHERE status = 'reserved'"
_MESSAGES = [{"role": "user", "content": "synthetic"}]
_REQUESTS = {
    "codex": ("/backend-api/codex/responses", {"input": "synthetic", "stream": True, "store": False}),
    "responses": ("/v1/responses", {"input": "synthetic"}),
    "chat stream": ("/v1/chat/completions", {"messages": _MESSAGES, "stream": True}),
    "chat": ("/v1/chat/completions", {"messages": _MESSAGES}),
    "claude stream": ("/v1/ccgpt/messages", {"messages": _MESSAGES, "max_tokens": 64, "stream": True}),
    "claude": ("/v1/ccgpt/messages", {"messages": _MESSAGES, "max_tokens": 64}),
}


@pytest.mark.parametrize("name", _REQUESTS)
async def test_disconnect_before_the_first_event_closes_the_connection(tmp_path: Path, name: str) -> None:
    path, body = _REQUESTS[name]
    env = {"AGENT_LB_PROXY_ACCOUNT_STREAM_LIMIT": "1", "AGENT_LB_HTTP_BRIDGE_FIRST_EVENT_TIMEOUT_SECONDS": "30"}
    async with _bridge_server(tmp_path, env=env) as (client, creates, _):
        key = (await client.post("/api/api-keys/", json={"name": "early"})).raise_for_status().json()["key"]

        async def ask() -> str:
            headers = {"session_id": "early", "User-Agent": "codex_cli_rs/0.101.0", "Authorization": f"Bearer {key}"}
            return (await client.post(path, headers=headers, json={"model": _MODEL, **body}, timeout=20)).text

        abandoned = asyncio.create_task(ask())
        _, closed = await asyncio.wait_for(creates.get(), timeout=8)
        with closing(sqlite3.connect(tmp_path / "store.db", isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            assert db.execute(_OPEN_RESERVATIONS).fetchone() == (1,)
            abandoned.cancel()
            await asyncio.sleep(0.5)
            db.execute("ROLLBACK")
            await asyncio.wait_for(closed.wait(), timeout=4)
            async with asyncio.timeout(4):
                while db.execute(_OPEN_RESERVATIONS).fetchone() != (0,):
                    await asyncio.sleep(0.05)

        answered = asyncio.create_task(ask())
        upstream, _ = await asyncio.wait_for(creates.get(), timeout=8)
        await _event(upstream, "resp_next", "in_progress")
        await _event(upstream, "resp_next", "completed")
        text = await answered
        assert any(end in text for end in ("resp_next", "message_stop", "end_turn", '"stop"'))
