from __future__ import annotations

import asyncio
import contextlib
import json
import random
import sqlite3
import string
from collections import Counter
from pathlib import Path

import httpx
import pytest
from aiohttp import web

from tests.e2e.test_http_bridge_receipts import _MODEL, _bridge_server, _event

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_OPENING = "The same opening words for every question. " * 16
_ROUNDS = 4
_AT_ONCE = 8


class _StandInProvider:
    def __init__(self) -> None:
        self.running: Counter[int] = Counter()
        self.most_running = 0
        self.sockets: dict[str, int] = {}
        self.answers: set[asyncio.Task[None]] = set()

    async def __call__(self, upstream: web.WebSocketResponse, request: dict) -> None:
        code = json.dumps(request["input"]).rsplit("CODE-", 1)[1][:7]
        self.sockets[code] = id(upstream)
        self.running[id(upstream)] += 1
        self.most_running = max(self.most_running, self.running[id(upstream)])
        answer = asyncio.create_task(self._answer(upstream, code))
        self.answers.add(answer)
        answer.add_done_callback(self.answers.discard)

    async def _answer(self, upstream: web.WebSocketResponse, code: str) -> None:
        try:
            await _event(upstream, f"resp_{code}", "in_progress")
            for part in (code[:3], code[3:]):
                await asyncio.sleep(random.uniform(0.01, 0.1))
                await upstream.send_json(
                    {"type": "response.output_text.delta", "item_id": "msg", "output_index": 0, "delta": part}
                )
            self.running[id(upstream)] -= 1
            await _event(upstream, f"resp_{code}", "completed")
        except ConnectionError:
            pass


def _codes(count: int) -> list[str]:
    return ["".join(random.choices(string.ascii_uppercase, k=7)) for _ in range(count)]


async def _ask(
    client: httpx.AsyncClient, code: str, *, hang_up: bool = False, session: str | None = None, after: str | None = None
) -> str | None:
    await asyncio.sleep(random.uniform(0, 0.08))
    body: dict = {
        "model": _MODEL,
        "instructions": "Repeat the code.",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": f"{_OPENING}CODE-{code}"}]}],
        "stream": True,
    }
    if after is not None:
        body["previous_response_id"] = after
    text = ""
    headers = {} if session is None else {"session_id": session}
    if session is None:
        body["prompt_cache_key"] = "one-key"
    async with client.stream("POST", "/backend-api/codex/responses", headers=headers, json=body) as response:
        if response.status_code in {409, 502} and session is not None:
            refusal = json.loads(await response.aread())["error"]["code"]
            assert refusal in {"bridge_socket_retired", "bridge_instance_mismatch"}
            return "refused"
        assert response.status_code == 200, (await response.aread()).decode()
        async for line in response.aiter_lines():
            if not line.startswith("data: {"):
                continue
            event = json.loads(line[6:])
            if hang_up and event["type"] == "response.created":
                return None
            if event["type"] == "response.output_text.delta":
                text += event["delta"]
            if event["type"] == "response.completed":
                assert event["response"]["id"] == f"resp_{code}"
    return text


@pytest.mark.parametrize("session", [None, "one-session"], ids=["same-key", "same-session"])
@pytest.mark.parametrize("hang_ups", [0, 3], ids=["all-stay", "some-hang-up"])
async def test_parallel_requests_use_separate_connections(tmp_path: Path, session: str | None, hang_ups: int) -> None:
    provider = _StandInProvider()
    async with _bridge_server(tmp_path, provider) as (client, _, _):
        for _ in range(_ROUNDS):
            codes = _codes(_AT_ONCE)
            answers = await asyncio.gather(
                *(_ask(client, code, session=session, hang_up=place < hang_ups) for place, code in enumerate(codes))
            )
            stayed = list(zip(answers, codes, strict=True))[hang_ups:]
            may_refuse = session is not None and hang_ups > 0
            assert [pair for pair in stayed if pair[0] != pair[1] and not (may_refuse and pair[0] == "refused")] == []
    assert provider.most_running == 1


async def test_follow_ups_of_one_answer_wait_for_their_connection(tmp_path: Path) -> None:
    provider = _StandInProvider()
    async with _bridge_server(tmp_path, provider) as (client, _, _):
        first, *codes = _codes(5)
        assert await _ask(client, first, session="followed") == first
        answers = await asyncio.gather(*(_ask(client, c, session="followed", after=f"resp_{first}") for c in codes))
    assert answers == codes
    assert {provider.sockets[code] for code in codes} == {provider.sockets[first]}
    assert provider.most_running == 1


async def test_a_live_conversation_takes_its_saved_row_back(tmp_path: Path) -> None:
    provider = _StandInProvider()
    async with _bridge_server(tmp_path, provider) as (client, _, _):
        first, second = _codes(2)
        assert await _ask(client, first, session="one-session") == first
        database = next(tmp_path.rglob("*.db"))
        with contextlib.closing(sqlite3.connect(database, timeout=10)) as db:
            assert db.execute("SELECT latest_response_id FROM http_bridge_sessions").fetchall() == [(f"resp_{first}",)]
            db.execute("UPDATE http_bridge_sessions SET owner_epoch = owner_epoch + 1")
            db.commit()
        assert await _ask(client, second, session="one-session") == second
        with contextlib.closing(sqlite3.connect(database, timeout=10)) as db:
            assert db.execute("SELECT latest_response_id FROM http_bridge_sessions").fetchall() == [(f"resp_{second}",)]
    assert len(set(provider.sockets.values())) == 1
