"""Measure files and table counts while a service with aged records restarts several times."""

import asyncio
import base64
import os
import random
import sqlite3
from contextlib import closing
from pathlib import Path

from tests.e2e.bridge_fixture import _MODEL, _bridge_server

from .bridge import Bridge
from .metrics import MIB, Meter
from .streams import ENDPOINT, enable_key, headers

COUNTS = {
    "http_bridge_sessions": "state",
    "http_bridge_session_aliases": "alias_kind",
    "sticky_sessions": "kind",
    "api_key_usage_reservations": "status",
}
AGED = {
    "http_bridge_sessions": ("created_at", "updated_at", "last_seen_at", "lease_expires_at", "closed_at"),
    "http_bridge_session_aliases": ("created_at", "updated_at"),
    "sticky_sessions": ("created_at", "updated_at"),
    "api_key_usage_reservations": ("created_at", "updated_at"),
}


def database():
    return closing(sqlite3.connect(Path.home() / "store.db", isolation_level=None))


def dumps() -> list[Path]:
    return list((Path.home() / "debug/response-create-dumps").glob("*"))


def census() -> dict:
    with database() as db:
        rows = {
            table: dict(db.execute(f"SELECT {field}, count(*) FROM {table} GROUP BY {field}"))
            for table, field in COUNTS.items()
        }
    return {**rows, "dump_files": len(dumps()), "dump_bytes": sum(path.stat().st_size for path in dumps())}


def age(days: int) -> None:
    """Move every record and dump into the past. This replaces waiting for a month between two starts."""
    with database() as db:
        for table, columns in AGED.items():
            values = ", ".join(f"{name} = strftime('%Y-%m-%d %H:%M:%f000', {name}, '-{days} days')" for name in columns)
            db.execute(f"UPDATE {table} SET {values}")
    for path in dumps():
        modified = path.stat().st_mtime - days * 86400
        os.utime(path, (modified, modified))


class Storage(Bridge):
    async def churn(self, client, key: str, first: int) -> None:
        count = self.work["sessions"]
        size = int(self.work["input_mib"] * MIB)
        data = base64.b64encode(random.Random(912).randbytes(size * 3 // 4 + 3)).decode()[:size]

        async def post(n: int, text: str, expected: str):
            response = await client.post(
                ENDPOINT,
                headers={**headers(n), "Authorization": "Bearer " + key},
                timeout=42,
                json={"model": _MODEL, "stream": True, "store": False, "input": text},
            )
            if expected not in response.text:
                raise RuntimeError(f"Missing {expected}, status {response.status_code}")

        self.stall = False
        for n in range(first, first + count):
            await post(n, "synthetic", "response.completed")
        self.stall = True
        failed = range(first + count, first + 2 * count)
        await asyncio.gather(*(post(n, data, "bridge_first_event_timeout") for n in failed))
        await asyncio.sleep(0.4)

    async def restart(self, meter: Meter, first: int | None) -> dict:
        async with _bridge_server(Path.home(), handler=self.handler, worker_module="benchmark.worker") as (
            client,
            _,
            pid,
        ):
            with meter.follow(pid):
                if first is None:
                    await asyncio.sleep(self.scenario["cleanup_s"])
                else:
                    await self.churn(client, await enable_key(client, sticky=True), first)
        self.check()
        return census()

    async def measure(self, meter: Meter) -> dict:
        count, rounds = self.work["sessions"], self.work["rounds"]
        after = []
        for n in range(rounds):
            meter.phase = f"round_{n + 1}"
            after.append(await self.restart(meter, 2 * count * n))
            age(self.scenario["age_days"])
        meter.phase = "cleanup"
        return {
            "outcomes": {"completed": count * rounds, "timeouts": count * rounds},
            "after_rounds": after,
            "after_cleanup": await self.restart(meter, None),
        }
