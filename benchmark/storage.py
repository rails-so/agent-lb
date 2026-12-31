"""Measure files and table counts in the fixture's temporary data directory."""

import asyncio
import base64
import random
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from tests.e2e.bridge_fixture import _MODEL

from .metrics import MIB
from .streams import ENDPOINT, enable_key, headers


def census() -> dict:
    tables = {
        "http_bridge_sessions": "state",
        "http_bridge_session_aliases": "alias_kind",
        "sticky_sessions": "kind",
        "api_key_usage_reservations": "status",
    }
    with closing(sqlite3.connect(Path.home() / "store.db")) as db:
        return {
            table: dict(db.execute(f"SELECT {field}, count(*) FROM {table} GROUP BY {field}"))
            for table, field in tables.items()
        }


async def storage(bridge, client) -> dict:
    key = await enable_key(client, sticky=True)
    count = bridge.work["sessions"]
    size = int(bridge.work["input_mib"] * MIB)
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

    for n in range(count):
        await post(n, "synthetic", "response.completed")
    bridge.stall = True
    await asyncio.gather(*(post(n + count, data, "bridge_first_event_timeout") for n in range(count)))
    await asyncio.sleep(0.4)
    return {"outcomes": {"completed": count, "timeouts": count}, "before_shutdown": census()}


async def cleanup(days: int) -> dict:
    from app.modules.proxy.durable_bridge_repository import DurableBridgeRepository
    from app.modules.proxy.sticky_repository import StickySessionsRepository

    dumps = Path.home() / "debug/response-create-dumps"
    result = {
        "after_shutdown": census(),
        "payloads": len(list(dumps.glob("*.gz"))),
        "metadata_files": len(list(dumps.glob("*.meta.json"))),
        "dump_bytes": sum(p.stat().st_size for p in dumps.iterdir() if p.is_file()) if dumps.exists() else 0,
    }
    engine = create_async_engine(f"sqlite+aiosqlite:///{Path.home() / 'store.db'}")
    try:
        async with AsyncSession(engine) as session:
            cutoff = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=days)
            result["purged_sticky"] = await StickySessionsRepository(session).purge_prompt_cache_before(cutoff)
            result["purged_bridge"] = await DurableBridgeRepository(session).purge_closed_before(cutoff)
    finally:
        await engine.dispose()
    result["after_purge"] = census()
    return result
