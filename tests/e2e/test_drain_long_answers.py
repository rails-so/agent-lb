from __future__ import annotations

import asyncio
import gzip
import json
import os
import signal
import socket
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from app.core.crypto import TokenEncryptor
from scripts import systemd_handoff
from tests.e2e.conftest import _make_auth_json

pytestmark = pytest.mark.e2e


AGENT = {"user-agent": "claude-cli/2.1.358 (external, sdk-cli)"}


def _event(name: str, body: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps({'type': name} | body)}\n\n".encode()


class _Upstream:
    def __init__(self) -> None:
        self.finish = asyncio.Event()

    async def messages(self, request: web.Request) -> web.StreamResponse:
        await request.read()
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        message = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": []}
        await response.write(
            _event("message_start", {"message": message | {"usage": {"input_tokens": 1, "output_tokens": 1}}})
        )
        await self.finish.wait()
        await response.write(_event("message_stop", {}))
        return response

    async def responses(self, request: web.Request) -> web.WebSocketResponse:
        upstream = web.WebSocketResponse()
        await upstream.prepare(request)
        async for _ in upstream:
            await upstream.send_json({"type": "response.created", "response": {"id": "resp_1"}})
            await self.finish.wait()
            await upstream.send_json({"type": "response.completed", "response": {"id": "resp_1"}})
        return upstream


@pytest.fixture
async def balancer(tmp_path):
    upstream = _Upstream()
    app = web.Application()
    app.router.add_post("/v1/messages", upstream.messages)
    app.router.add_get("/backend-api/codex/responses", upstream.responses)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key_file = tmp_path / "key"
    encryptor = TokenEncryptor(key_file=key_file)
    async with TestServer(app) as server:
        env = {
            **os.environ,
            "AGENT_LB_DATA_DIR": str(tmp_path),
            "AGENT_LB_ENCRYPTION_KEY_FILE": str(key_file),
            "AGENT_LB_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'store.db'}",
            "AGENT_LB_ANTHROPIC_UPSTREAM_BASE_URL": str(server.make_url("/")).rstrip("/"),
            "AGENT_LB_UPSTREAM_BASE_URL": str(server.make_url("/backend-api")),
            "AGENT_LB_USAGE_REFRESH_ENABLED": "false",
            "AGENT_LB_MODEL_REGISTRY_ENABLED": "false",
            "UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN": "60",
        }
        with (tmp_path / "agent-lb.log").open("w") as log:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "app.cli", "--port", str(port), env=env, stdout=log, stderr=log
            )
            try:
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", timeout=20, trust_env=False, headers=AGENT
                ) as client:
                    async with asyncio.timeout(40):
                        while process.returncode is None:
                            try:
                                if (await client.get("/health/ready")).is_success:
                                    break
                            except httpx.TransportError:
                                pass
                            await asyncio.sleep(0.1)
                    assert process.returncode is None, (tmp_path / "agent-lb.log").read_text()[-3000:]
                    auth = json.dumps(_make_auth_json("drain", "drain@example.invalid"))
                    imported = await client.post(
                        "/api/accounts/import", files={"auth_json": ("auth.json", auth, "application/json")}
                    )
                    assert imported.is_success, imported.text
                    now = datetime.now(timezone.utc).replace(tzinfo=None)
                    db = sqlite3.connect(tmp_path / "store.db", isolation_level=None, timeout=10)
                    db.execute(
                        "INSERT INTO accounts (id, email, provider, plan_type, access_token_encrypted,"
                        " refresh_token_encrypted, last_refresh, status, access_expires_at)"
                        " VALUES ('claude', 'claude@example.invalid', 'anthropic', 'claude', ?, ?, ?, 'active', ?)",
                        (
                            encryptor.encrypt("token"),
                            encryptor.encrypt("refresh"),
                            now.isoformat(" "),
                            (now + timedelta(days=1)).isoformat(" "),
                        ),
                    )
                    db.close()
                    yield upstream, client, port, process
            finally:
                upstream.finish.set()
                if process.returncode is None:
                    process.kill()
                await process.wait()


async def test_stopping_finishes_running_answers_and_takes_no_new_ones(balancer):
    upstream, client, port, process = balancer
    ask = {"model": "claude-opus-5-5", "max_tokens": 16, "stream": True, "messages": [{"role": "user", "content": "x"}]}
    turn = json.dumps({"type": "response.create", "model": "gpt-5.2", "input": "x", "stream": True})
    url = f"ws://127.0.0.1:{port}/backend-api/codex/responses"
    async with (
        client.stream("POST", "/v1/messages", json=ask) as answer,
        connect(url, proxy=None) as busy,
        connect(url, proxy=None) as idle,
    ):
        assert answer.status_code == 200, await answer.aread()
        lines = answer.aiter_lines()
        assert await anext(lines) == "event: message_start"
        await busy.send(turn)
        assert json.loads(await busy.recv())["type"] == "response.created"
        assert systemd_handoff.answers_running(port) == 1

        process.send_signal(signal.SIGTERM)
        with pytest.raises(ConnectionClosed):
            async with asyncio.timeout(15):
                await idle.recv()
        with pytest.raises(httpx.ConnectError):
            async with httpx.AsyncClient(trust_env=False) as late:
                await late.get(f"http://127.0.0.1:{port}/health")
        await asyncio.sleep(3)
        assert process.returncode is None
        upstream.finish.set()

        assert "event: message_stop" in [line async for line in lines]
        assert json.loads(await busy.recv())["type"] == "response.completed"
        with pytest.raises(ConnectionClosed) as closed:
            async with asyncio.timeout(15):
                await busy.recv()
        assert closed.value.rcvd.code == 1012
    async with asyncio.timeout(20):
        await process.wait()
    assert process.returncode in {0, -signal.SIGTERM}


def test_stop_time_follows_the_unit():
    assert systemd_handoff.parse_span("47min") == 2820
    assert systemd_handoff.parse_span("1h 1min 30s") == 3690
    assert systemd_handoff.parse_span("1d 2h") == 93600


async def test_a_request_still_being_sent_at_the_stop_is_answered(balancer):
    upstream, _, port, process = balancer
    upstream.finish.set()
    ask = {"model": "claude-opus-5-5", "max_tokens": 16, "stream": True, "messages": [{"role": "user", "content": "x"}]}
    body = gzip.compress(json.dumps(ask).encode())
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        b"POST /v1/messages HTTP/1.1\r\nhost: 127.0.0.1\r\ncontent-type: application/json\r\ncontent-encoding: gzip\r\n"
        + f"user-agent: {AGENT['user-agent']}\r\ncontent-length: {len(body)}\r\n\r\n".encode()
        + body[:20]
    )
    await writer.drain()
    await asyncio.sleep(1)
    process.send_signal(signal.SIGTERM)
    await asyncio.sleep(1)
    writer.write(body[20:])
    async with asyncio.timeout(20):
        answer = await reader.read()
    writer.close()
    assert answer.startswith(b"HTTP/1.1 200"), answer[:300]
    assert b"message_stop" in answer


async def _until_quiet(health: str) -> None:
    async with asyncio.timeout(10):
        while systemd_handoff.edge_busy(["agent-lb-edge"], health):
            await asyncio.sleep(0.1)


async def test_local_balancer_update_waits_for_its_last_answer(balancer):
    upstream, client, port, _ = balancer
    health = f"http://127.0.0.1:{port}/health"
    await _until_quiet(health)
    ask = {"model": "claude-opus-5-5", "max_tokens": 16, "stream": True, "messages": [{"role": "user", "content": "x"}]}
    async with client.stream("POST", "/v1/messages", json=ask) as answer:
        lines = answer.aiter_lines()
        await anext(lines)
        assert systemd_handoff.edge_busy(["agent-lb-edge"], health)
        assert not systemd_handoff.edge_busy(["agent-lb", "agent-lb-front"], health)
        upstream.finish.set()
        assert "event: message_stop" in [line async for line in lines]
    await _until_quiet(health)
