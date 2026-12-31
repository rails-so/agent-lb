from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from aiohttp import web

_MODEL = "gpt-5.2"
type _Creates = asyncio.Queue[tuple[web.WebSocketResponse, asyncio.Event]]
type _Provider = Callable[[web.WebSocketResponse, dict], Awaitable[None]]


async def _import_account(client: httpx.AsyncClient, account_id: str) -> None:
    claims = {
        "email": f"{account_id}@example.invalid",
        "exp": int(time.time()) + 3600,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "plus",
        },
    }
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    auth = {
        "tokens": {
            "idToken": f"fixture.{encoded}.signature",
            "accessToken": f"fixture.{encoded}.signature",
            "refreshToken": "synthetic-fixture-refresh",
            "accountId": account_id,
        }
    }
    imported = await client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth), "application/json")}
    )
    assert imported.status_code == 200, imported.text


@asynccontextmanager
async def _bridge_server(
    tmp_path: Path,
    provider: _Provider | None = None,
    *,
    handler: Callable[[web.Request], Awaitable[web.WebSocketResponse]] | None = None,
    worker_module: str = "app.cli",
    env: dict[str, str] | None = None,
) -> AsyncIterator[tuple[httpx.AsyncClient, _Creates, int]]:
    creates: _Creates = asyncio.Queue()

    async def responses(request: web.Request) -> web.WebSocketResponse:
        upstream = web.WebSocketResponse()
        await upstream.prepare(request)
        closed = asyncio.Event()
        try:
            async for message in upstream:
                assert message.type == web.WSMsgType.TEXT and message.json()["type"] == "response.create"
                creates.put_nowait((upstream, closed))
                if provider is not None:
                    await provider(upstream, message.json())
        finally:
            closed.set()
        return upstream

    app = web.Application()
    app.router.add_get("/backend-api/codex/responses", handler or responses)
    runner = web.AppRunner(app, shutdown_timeout=1)
    await runner.setup()
    upstream_listener = socket.socket()
    upstream_listener.bind(("127.0.0.1", 0))
    upstream_port = upstream_listener.getsockname()[1]
    await web.SockSite(runner, upstream_listener).start()
    with socket.socket() as port_probe:
        port_probe.bind(("127.0.0.1", 0))
        port = port_probe.getsockname()[1]

    server_env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_LB_")}
    server_env.update(
        AGENT_LB_DATA_DIR=str(tmp_path),
        AGENT_LB_DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'store.db'}",
        AGENT_LB_ENCRYPTION_KEY_FILE=str(tmp_path / "encryption.key"),
        AGENT_LB_UPSTREAM_BASE_URL=f"http://127.0.0.1:{upstream_port}/backend-api",
        AGENT_LB_DASHBOARD_AUTH_MODE="disabled",
        AGENT_LB_DASHBOARD_BOOTSTRAP_TOKEN="synthetic-fixture-bootstrap",
        AGENT_LB_USAGE_REFRESH_ENABLED="false",
        AGENT_LB_MODEL_REGISTRY_ENABLED="false",
        AGENT_LB_ACCOUNT_PULSE_ENABLED="false",
        AGENT_LB_AUTH_GUARDIAN_ENABLED="false",
        AGENT_LB_QUOTA_PLANNER_SCHEDULER_ENABLED="false",
        AGENT_LB_ACCOUNTS_CACHE_WARMER_ENABLED="false",
        AGENT_LB_RESET_CREDIT_AUTO_REDEEM_ENABLED="false",
        AGENT_LB_HTTP_RESPONSES_SESSION_BRIDGE_ENABLED="true",
        AGENT_LB_HTTP_BRIDGE_FIRST_EVENT_TIMEOUT_SECONDS="4",
        AGENT_LB_PROXY_UNAUTHENTICATED_PLUS_CONCURRENCY_LIMIT="0",
        AGENT_LB_SSE_KEEPALIVE_INTERVAL_SECONDS="0.1",
        AGENT_LB_CONVERSATION_ARCHIVE_DIR=str(tmp_path / "archive"),
    )
    server_env.update(env or {})
    root = Path(__file__).resolve().parents[2]
    with (tmp_path / "server.log").open("w+") as log:
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                worker_module,
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=root,
            env=server_env,
            stdout=log,
            stderr=log,
        )
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=12) as client:
                async with asyncio.timeout(30):
                    while True:
                        if server.poll() is not None:
                            log.seek(0)
                            raise RuntimeError(f"isolated bridge exited: {log.read()}")
                        try:
                            if (await client.get("/health/ready")).status_code == 200:
                                break
                        except httpx.ConnectError:
                            pass
                        await asyncio.sleep(0.1)
                await _import_account(client, "bridge-fixture")
                yield client, creates, server.pid
        finally:
            server.terminate()
            try:
                await asyncio.to_thread(server.wait, timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                await asyncio.to_thread(server.wait)
            await runner.cleanup()


async def _event(upstream: web.WebSocketResponse, response_id: str, status: str) -> None:
    await upstream.send_json(
        {
            "type": "response.created" if status == "in_progress" else "response.completed",
            "response": {"id": response_id, "object": "response", "status": status, "output": []},
        }
    )
