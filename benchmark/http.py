"""HTTP request bodies, early disconnects and idle sessions through the real bridge."""

import asyncio
import gzip
import json
import random
import sqlite3
from contextlib import closing
from pathlib import Path

from tests.e2e.bridge_fixture import _MODEL, _bridge_server

from .bridge import Bridge, Peer
from .metrics import MIB, Meter
from .streams import ENDPOINT, enable_key, headers, send_frames

PATHS = {"codex": ENDPOINT, "chat": "/v1/chat/completions", "claude": "/v1/ccgpt/messages"}


def body(api: str, text: str) -> dict:
    messages = [{"role": "user", "content": text}]
    if api == "codex":
        return {"model": _MODEL, "input": text, "stream": True, "store": False}
    if api == "chat":
        return {"model": _MODEL, "messages": messages, "stream": True}
    return {"model": "claude-sonnet-4-5", "max_tokens": 1024, "messages": messages, "stream": True}


class Bodies(Bridge):
    """Hold every request of a case open, so that all input buffers are live together. Each case gets a new worker."""

    async def answer(self, peer: Peer, number: int) -> None:
        await asyncio.wait_for(self.barrier.wait(), timeout=20)
        await asyncio.sleep(self.scenario["hold_s"])
        await send_frames(peer.ws, number, 1, 1024)

    async def measure(self, meter: Meter) -> dict:
        cases = [(api, encoding) for api in self.work["apis"] for encoding in self.work["encodings"]]
        for api, encoding in cases:
            async with _bridge_server(Path.home(), handler=self.handler, worker_module="benchmark.worker") as (
                client,
                _,
                pid,
            ):
                meter.phase = "warmup"
                with meter.follow(pid):
                    key = await enable_key(client)
                    meter.phase = f"{api}_{encoding}"
                    await self.wave(client, key, api, encoding)
                    await asyncio.sleep(self.work["idle_s"])
            self.check()
        return {"outcomes": {"completed": len(cases) * self.work["concurrency"]}}

    async def wave(self, client, key: str, api: str, encoding: str) -> None:
        count = self.work["concurrency"]
        size = int(self.work["input_mib"] * MIB)
        text = random.Random(52).randbytes(size // 2 + 1).hex()[:size]
        self.barrier = asyncio.Barrier(count)

        async def post(session: int) -> None:
            data = json.dumps(body(api, f"{session:05d}{text}")).encode()
            extra = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
            if encoding == "gzip":
                data = gzip.compress(data, compresslevel=1)
                extra["Content-Encoding"] = "gzip"
            response = await client.post(PATHS[api], headers={**headers(session), **extra}, content=data, timeout=60)
            end = "response.completed" if api == "codex" else "message_stop"
            if end not in response.text:
                raise RuntimeError(f"Missing {end}, status {response.status_code}")

        await asyncio.gather(*(post(n) for n in range(count)))


class Cancel(Bridge):
    """Disconnect before the first event while another process holds the database write lock."""

    async def run(self, client, meter: Meter) -> dict:
        self.stall = True
        count = self.work["clients"]
        result = {}
        for api, path in PATHS.items():
            meter.phase = api
            start = len(self.peers)

            async def ask(number: int) -> None:
                async with self.stream(client, f"{api}-{number}", path, body(api, "synthetic")) as response:
                    await response.aread()

            tasks = [asyncio.create_task(ask(n)) for n in range(count)]
            async with asyncio.timeout(8):
                while sum(peer.creates for peer in self.peers[start:]) < count:
                    await asyncio.sleep(0.02)
            with closing(sqlite3.connect(Path.home() / "store.db", isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.sleep(self.scenario["lock_s"])
                db.execute("ROLLBACK")

            async def held() -> dict:
                live = await asyncio.gather(*(peer.live() for peer in self.peers[start:]))
                return {"open_sockets": sum(live), **await meter.snapshot()}

            await asyncio.sleep(self.scenario["settle_s"])
            result[api] = {"soon": await held()}
            await asyncio.sleep(self.scenario["late_s"])
            result[api]["late"] = await held()
            result[api]["requests_after_disconnect"] = sum(peer.creates for peer in self.peers[start:]) - count
        self.check()
        return {"outcomes": {"completed": 0, "disconnected": count * len(PATHS)}, **result}


class Idle(Bridge):
    """Let sessions expire while no request arrives. One stream stays active for the whole wait."""

    async def answer(self, peer: Peer, number: int) -> None:
        wait = self.work["wait_s"] if number == 1 else 0
        await send_frames(peer.ws, number, wait * 4, 64, 0.25)

    async def run(self, client, meter: Meter) -> dict:
        async def finish(session: int) -> bool:
            async with self.stream(client, session) as response:
                return b"response.completed" in await response.aread()

        active = asyncio.create_task(finish(0))
        async with asyncio.timeout(8):
            while not self.peers:
                await asyncio.sleep(0.02)
        count = self.work["sessions"]
        completed = sum(await asyncio.gather(*(finish(n + 1) for n in range(count))))
        used = await meter.snapshot()
        meter.phase = "idle"
        await asyncio.sleep(self.work["wait_s"] - 2)
        live = await asyncio.gather(*(peer.live() for peer in self.peers[1:]))
        idle = await meter.snapshot()
        completed += await active
        if completed != count + 1:
            raise RuntimeError("Incomplete stream")
        self.check()
        return {
            "outcomes": {"completed": completed},
            "after_use": used,
            "idle": {"open_sockets": sum(live), **idle},
        }
