"""Exercise HTTP streaming, disconnects and cleanup through the real bridge."""

import asyncio
import json

from aiohttp import WSMsgType, web

from tests.e2e.bridge_fixture import _MODEL, _import_account

from .metrics import MIB, Meter
from .streams import ENDPOINT, headers, send_frames


class Peer:
    def __init__(self, stall: bool):
        self.ws = web.WebSocketResponse(max_msg_size=16 * MIB, autoclose=False, autoping=False)
        self.stall = stall
        self.closing = asyncio.Event()
        self.release = asyncio.Event()
        self.pong = asyncio.Event()
        self.creates = 0

    async def live(self) -> bool:
        if self.ws.closed:
            return False
        try:
            await self.ws.ping(b"probe")
            await asyncio.wait_for(self.pong.wait(), timeout=1)
            return True
        except (ConnectionError, TimeoutError):
            return False


class Bridge:
    def __init__(self, scenario: dict, workload: dict):
        self.scenario = scenario
        self.work = workload
        self.peers: list[Peer] = []
        self.stall = False
        self.failures: list[str] = []

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        peer = Peer(self.stall)
        if self.scenario["name"] == "failover":
            self.stall = False
        ws = peer.ws
        await ws.prepare(request)
        self.peers.append(peer)
        number = len(self.peers)
        try:
            while True:
                msg = await ws.receive()
                if msg.type == WSMsgType.PING:
                    await ws.pong(msg.data)
                elif msg.type == WSMsgType.PONG:
                    if msg.data == b"probe":
                        peer.pong.set()
                elif msg.type == WSMsgType.TEXT:
                    if msg.json()["type"] != "response.create":
                        raise RuntimeError("Unexpected provider message")
                    peer.creates += 1
                    if not peer.stall:
                        await send_frames(ws, number, self.scenario.get("frames", 0), 65536)
                else:
                    if msg.type == WSMsgType.CLOSE and peer.stall and self.scenario["name"] == "failover":
                        peer.closing.set()
                        await asyncio.wait_for(peer.release.wait(), timeout=14)
                    await ws.close(drain=False)
                    break
        except Exception as exc:
            self.failures.append(type(exc).__name__)
            raise
        return ws

    async def run(self, client, meter: Meter) -> dict:
        meter.phase = self.scenario["name"]
        if self.scenario["name"] == "storage":
            from .storage import storage

            result = await storage(self, client)
        elif self.scenario["name"] == "slow_reader":
            result = await self.slow_reader(client, meter)
        else:
            result = await self.failover(client, meter)
        if self.failures:
            raise RuntimeError(f"Provider errors: {self.failures}")
        return result

    def stream(self, client, session):
        return client.stream(
            "POST",
            ENDPOINT,
            headers=headers(session),
            timeout=30,
            json={"model": _MODEL, "input": "synthetic", "stream": True, "store": False},
        )

    async def slow_reader(self, client, meter: Meter) -> dict:
        frames = completed = size = 0
        async with self.stream(client, 1) as response:
            response.raise_for_status()
            await asyncio.sleep(self.work["pause_s"])
            paused = await meter.snapshot()
            meter.phase = "resume"
            async for line in response.aiter_lines():
                if not line.startswith("data:") or line.endswith("[DONE]"):
                    continue
                event = json.loads(line[5:])
                if event["type"] == "response.output_text.delta":
                    frames += 1
                    size += len(event["delta"])
                completed += event["type"] == "response.completed"
        if completed != 1 or frames != self.scenario["frames"] or size != frames * 65536:
            raise RuntimeError("Incomplete slow-reader stream")
        await asyncio.sleep(0.5)
        return {
            "outcomes": {"completed": completed, "frames": frames, "bytes": size},
            "paused": paused,
            "drained": await meter.snapshot(),
        }

    async def failover(self, client, meter: Meter) -> dict:
        rounds = self.work["rounds"]
        drop = self.work["disconnect"]
        delay = self.scenario["close_delay_s"]
        for n in range(rounds + 1):
            await _import_account(client, f"extra-{n}")
        replacements = []
        samples = []
        try:
            for n in range(rounds):
                meter.phase = f"round_{n + 1}"
                start = len(self.peers)
                self.stall = True
                async with self.stream(client, n) as response:
                    response.raise_for_status()
                    async with asyncio.timeout(12):
                        while len(self.peers) < start + 2:
                            await asyncio.sleep(0.02)
                        first, replacement = self.peers[start:]
                        await first.closing.wait()
                        replacements.append(replacement)
                    if not drop:
                        await asyncio.sleep(delay)
                        first.release.set()
                        if b"response.completed" not in await response.aread():
                            raise RuntimeError("Failover control did not complete")
                if drop:
                    await asyncio.sleep(delay)
                    first.release.set()
                await asyncio.sleep(0.6)
                samples.append(await meter.snapshot())
            meter.phase = "idle"
            await asyncio.sleep(12)
            async with self.stream(client, rounds) as response:
                if b"response.completed" not in await response.aread():
                    raise RuntimeError("Post-expiry request failed")
            await asyncio.sleep(1.5)
            live = await asyncio.gather(*(peer.live() for peer in replacements))
            after_prune = await meter.snapshot()
        finally:
            for peer in self.peers:
                peer.release.set()
            await asyncio.gather(*(peer.ws.close() for peer in self.peers if not peer.ws.closed))
        await asyncio.sleep(1.5)
        return {
            "outcomes": {"disconnected": rounds if drop else 0, "completed": 1 if drop else rounds + 1},
            "replacement_creates": sum(peer.creates for peer in replacements),
            "replacements_alive_after_prune": sum(live),
            "after_rounds": samples,
            "after_prune": after_prune,
            "after_peers_close": await meter.snapshot(),
        }
