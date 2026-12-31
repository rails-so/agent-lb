from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from tests.e2e.bridge_fixture import _MODEL, _bridge_server, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_FRAMES = 160
_FRAME = "x" * 256 * 1024


class _Provider:
    """Send a very long answer to the slow client and a short one to every other client."""

    def __init__(self) -> None:
        self.sent = 0
        self.closed = asyncio.Event()

    async def __call__(self, upstream, request) -> None:
        slow = "slow" in json.dumps(request["input"])
        await _event(upstream, "resp_slow" if slow else "resp_quick", "in_progress")
        try:
            for number in range(_FRAMES if slow else 1):
                await upstream.send_json(
                    {
                        "type": "response.output_text.delta",
                        "item_id": "m",
                        "output_index": 0,
                        "delta": f"{number}:{_FRAME}",
                    }
                )
                self.sent += slow
        except ConnectionError:
            self.closed.set()
            return
        await _event(upstream, "resp_slow" if slow else "resp_quick", "completed")


def _ask(client: httpx.AsyncClient, name: str):
    body = {"model": _MODEL, "input": name, "stream": True, "store": False}
    return client.stream("POST", "/backend-api/codex/responses", headers={"session_id": name}, json=body)


async def _events(response: httpx.Response) -> list[dict]:
    lines = [line async for line in response.aiter_lines()]
    return [json.loads(line[6:]) for line in lines if line.startswith("data: {")]


def _numbers(events: list[dict]) -> list[int]:
    return [int(event["delta"].split(":")[0]) for event in events if event["type"] == "response.output_text.delta"]


async def _provider_paused(provider: _Provider) -> None:
    async with asyncio.timeout(8):
        before = -1
        while provider.sent == 0 or provider.sent != before:
            before = provider.sent
            await asyncio.sleep(0.5)
    assert provider.sent < _FRAMES * 3 // 4


async def _slot_is_free(client: httpx.AsyncClient) -> None:
    """Wait until another request can use the only stream slot of the account."""
    async with asyncio.timeout(8):
        while True:
            async with _ask(client, "quick") as response:
                if response.status_code == 200 and (await _events(response))[-1]["type"] == "response.completed":
                    return
            await asyncio.sleep(0.1)


async def test_paused_client_pauses_only_its_own_provider_stream(tmp_path: Path) -> None:
    provider = _Provider()
    async with _bridge_server(tmp_path, provider) as (client, _, _):
        async with _ask(client, "slow") as slow:
            await _provider_paused(provider)
            async with _ask(client, "quick") as quick:
                assert (await _events(quick))[-1]["type"] == "response.completed"
            events = await _events(slow)
        assert _numbers(events) == list(range(_FRAMES))
        assert events[-1]["type"] == "response.completed"


async def test_client_that_stops_reading_gets_an_explicit_failure(tmp_path: Path) -> None:
    provider = _Provider()
    env = {"AGENT_LB_HTTP_BRIDGE_SLOW_CLIENT_TIMEOUT_SECONDS": "1", "AGENT_LB_PROXY_ACCOUNT_STREAM_LIMIT": "1"}
    async with _bridge_server(tmp_path, provider, env=env) as (client, _, _):
        async with _ask(client, "slow") as slow:
            await _provider_paused(provider)
            await _slot_is_free(client)
            events = await _events(slow)
        received = _numbers(events)
        assert received == list(range(len(received))) and received
        assert events[-1]["type"] == "response.failed"
        assert events[-1]["response"]["error"]["code"] == "client_too_slow"


async def test_paused_client_that_leaves_releases_the_provider_stream(tmp_path: Path) -> None:
    provider = _Provider()
    env = {"AGENT_LB_PROXY_ACCOUNT_STREAM_LIMIT": "1"}
    async with _bridge_server(tmp_path, provider, env=env) as (client, _, _):
        async with _ask(client, "slow"):
            await _provider_paused(provider)
        await _slot_is_free(client)
        await asyncio.wait_for(provider.closed.wait(), timeout=12)
