"""Real Codex WebSocket requests against a bounded local provider."""

import asyncio
import json
import time
from collections import Counter

from aiohttp import WSMsgType, web
from websockets.asyncio.client import connect

from tests.e2e.bridge_fixture import _MODEL, _event

from .metrics import MIB, Meter

ENDPOINT = "/backend-api/codex/responses"


def headers(session: int) -> dict:
    return {"session_id": f"synthetic-{session}", "User-Agent": "codex_cli_rs/0.101.0"}


async def enable_key(client, sticky: bool = False) -> str:
    settings = {
        "stickyThreadsEnabled": sticky,
        "preferEarlierResetAccounts": False,
        "totpRequiredOnLogin": False,
        "apiKeyAuthEnabled": True,
    }
    (await client.put("/api/settings", json=settings)).raise_for_status()
    response = await client.post("/api/api-keys/", json={"name": "isolated"})
    return response.raise_for_status().json()["key"]


async def send_frames(ws, number: int, count: int, size: int, interval: float = 0) -> None:
    rid = f"resp_benchmark_{number}"
    await _event(ws, rid, "in_progress")
    delta = {"type": "response.output_text.delta", "response_id": rid, "delta": "x" * size}
    for _ in range(count):
        await ws.send_json(delta)
        await asyncio.sleep(interval)
    await _event(ws, rid, "completed")


class Streams:
    def __init__(self, scenario: dict, workload: dict):
        self.scenario = scenario
        self.work = workload
        self.size = int(workload["input_mib"] * MIB)
        self.retries = scenario["name"] == "retries"
        self.pool = asyncio.Semaphore(scenario.get("slots", 1))
        self.barrier = asyncio.Barrier(workload["concurrency"])
        self.active = False
        self.arrivals = self.pending = self.peak_pending = self.late = self.received = self.dropped = 0
        self.after_clients = 0
        self.clients_done = False
        self.clients = Counter()
        self.failures: list[str] = []

    async def handshake(self) -> None:
        self.arrivals += 1
        first = self.arrivals <= self.scenario["slots"]
        self.pending += 1
        self.peak_pending = max(self.peak_pending, self.pending)
        try:
            async with self.pool:
                await asyncio.sleep(self.scenario["initial_handshake_s" if first else "handshake_s"])
        finally:
            self.pending -= 1

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=16 * MIB)
        try:
            if self.active and self.retries:
                await self.handshake()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    raise RuntimeError("Expected a text frame")
                body = msg.json()
                if body["type"] != "response.create" or body["model"] != _MODEL:
                    raise RuntimeError("Unexpected provider request")
                text = body["input"][0]["content"][0]["text"]
                if not self.active:
                    await send_frames(ws, 0, 1, 2)
                    continue
                if len(text) != self.size:
                    raise RuntimeError("Input size changed")
                self.received += 1
                self.after_clients += self.clients_done
                number = int(text[:5])
                self.late += self.clients[number] == 0
                if self.retries:
                    await send_frames(ws, self.received, 1, 2)
                else:
                    await asyncio.wait_for(self.barrier.wait(), timeout=20)
                    await send_frames(ws, number, self.scenario["frames"], 1024, self.scenario["interval_s"])
        except ConnectionError:
            self.dropped += 1
        except Exception as exc:
            self.failures.append(type(exc).__name__)
            raise
        return ws

    async def turn(self, number: int) -> str:
        size = self.size if number else 1024
        text = f"{number:05d}" + "b" * (size - 5)
        payload = json.dumps(
            {
                "type": "response.create",
                "model": _MODEL,
                "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]}],
                "stream": True,
                "store": False,
            }
        )
        request_headers = {**headers(number), "Authorization": "Bearer " + self.key}
        for _ in range(self.work.get("attempts", 1)):
            async with connect(
                self.uri,
                additional_headers=request_headers,
                compression=None,
                proxy=None,
                open_timeout=8,
                close_timeout=0.5,
            ) as ws:
                self.attempts += 1
                await ws.send(payload)
                self.clients[number] += 1
                try:
                    frames = size_received = 0
                    async with asyncio.timeout(self.work.get("deadline_s", 90) if number else 10):
                        while True:
                            event = json.loads(await ws.recv())
                            if event["type"] == "response.output_text.delta":
                                frames += 1
                                size_received += len(event["delta"])
                            if event["type"] == "response.completed":
                                burst = number and not self.retries
                                if burst and event["response"]["id"] != f"resp_benchmark_{number}":
                                    raise RuntimeError("Mismatched provider response ID")
                                if frames != (self.scenario["frames"] if burst else 1) or size_received != (
                                    frames * 1024 if burst else 2
                                ):
                                    raise RuntimeError("Incomplete stream")
                                return "completed"
                            if event["type"] in {"error", "response.failed"}:
                                return "errors"
                except TimeoutError:
                    self.expired += 1
                finally:
                    self.clients[number] -= 1
        return "gave_up"

    async def run(self, client, meter: Meter) -> dict:
        self.uri = f"ws://127.0.0.1:{client.base_url.port}{ENDPOINT}"
        self.key = await enable_key(client)
        self.attempts = self.expired = 0
        if await self.turn(0) != "completed":
            raise RuntimeError("Warmup did not complete")
        await asyncio.sleep(0.35)
        self.attempts = 0
        self.active = True
        count = self.work["concurrency"]
        if self.retries:
            meter.phase = "waves"
            start = time.monotonic()

            async def scheduled(index: int):
                await asyncio.sleep(max(0, start + index // count - time.monotonic()))
                return await self.turn(index + 1)

            outcomes = Counter(await asyncio.gather(*(scheduled(n) for n in range(count * self.work["waves"]))))
            self.clients_done = True
            meter.phase = "drain"
            async with asyncio.timeout(90):
                while self.pending:
                    await asyncio.sleep(0.1)
            await asyncio.sleep(1)
        else:
            outcomes = Counter()
            for burst in range(self.work["bursts"]):
                meter.phase = f"burst_{burst + 1}"
                outcomes.update(await asyncio.gather(*(self.turn(burst * count + n + 1) for n in range(count))))
                meter.phase = f"idle_{burst + 1}"
                await asyncio.sleep(self.work["idle_s"])
            if outcomes["completed"] != self.attempts or self.received != self.attempts:
                raise RuntimeError(f"Incomplete burst: {outcomes}")
        if self.failures or not self.received:
            raise RuntimeError(f"Provider did not process the workload correctly: {self.failures}")
        return {
            "outcomes": {
                "completed": 0,
                "gave_up": 0,
                "errors": 0,
                **outcomes,
                "attempts": self.attempts,
                "expired": self.expired,
            },
            "provider": {
                "received": self.received,
                "received_without_waiting_client": self.late,
                "received_after_all_clients_closed": self.after_clients,
                "peak_pending_handshakes": self.peak_pending,
                "dropped_sends": self.dropped,
            },
        }
