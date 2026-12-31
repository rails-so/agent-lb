from __future__ import annotations

import asyncio
import time

import pytest
import pytest_asyncio
from sqlalchemy import event

from app.core import shutdown, startup
from app.db.session import engine
from app.modules.health import api as health_api

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def statements(client):
    async with asyncio.timeout(10):
        while not startup._bridge_registration_complete:
            await asyncio.sleep(0.01)
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement == "SELECT 1" or "bridge_ring_members" in statement:
            seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    health_api.forget_ready()
    yield seen
    health_api.forget_ready()
    event.remove(engine.sync_engine, "before_cursor_execute", record)


async def test_ready_answers_from_the_last_heartbeat_without_the_database(client, statements):
    asked = await client.get("/health/ready")
    assert asked.status_code == 200
    assert len(statements) == 2

    await health_api.keep_ready()
    statements.clear()
    for _ in range(5):
        kept = await client.get("/health/ready")
        assert (kept.status_code, kept.json()) == (200, asked.json())
    assert statements == []


async def test_ready_asks_the_database_again_once_the_heartbeat_is_old_or_failed(client, statements):
    await health_api.keep_ready()
    now = time.monotonic()
    assert health_api.kept_ready(now) is not None
    assert health_api.kept_ready(now + health_api.KEPT_READY_SECONDS) is None

    health_api.forget_ready()
    statements.clear()
    assert (await client.get("/health/ready")).status_code == 200
    assert len(statements) == 2


async def test_a_draining_gateway_is_not_ready_whatever_it_remembers(client, statements):
    await health_api.keep_ready()
    shutdown.set_draining(True)
    try:
        assert (await client.get("/health/ready")).status_code == 503
    finally:
        shutdown.set_draining(False)
