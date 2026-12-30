from __future__ import annotations

import asyncio
import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.sqlite_dialect import sqlite_url
from app.db.sqlite_pool import SQLiteBurstPool

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_COUNT_TO = "with recursive n(i) as (select 1 union all select i + 1 from n where i < {}) select count(*) from n"


def _engine(path, **options):
    return create_async_engine(sqlite_url(f"sqlite+aiosqlite:///{path}"), poolclass=SQLiteBurstPool, **options)


def _stored(path) -> list[int]:
    with sqlite3.connect(path) as other:
        return [row[0] for row in other.execute("select a from t order by a")]


async def test_statements_return_what_sqlite_reports_and_commits_are_visible_elsewhere(tmp_path):
    path = tmp_path / "trip.db"
    engine = _engine(path)
    try:
        async with engine.begin() as db:
            await db.execute(text("create table t (a integer primary key, b text)"))
            single = await db.execute(text("insert into t values (:a, :b)"), {"a": 7, "b": "seven"})
            assert (single.rowcount, single.lastrowid) == (1, 7)
            await db.execute(text("insert into t values (:a, :b)"), [{"a": 8, "b": "x"}, {"a": 9, "b": "x"}])
            assert (await db.execute(text("update t set b = 'y' where a > 7"))).rowcount == 2
            returned = await db.execute(text("insert into t values (10, 'z') returning a, b"))
            assert returned.one() == (10, "z")
            assert _stored(path) == []
        assert _stored(path) == [7, 8, 9, 10]
        async with engine.connect() as db:
            assert (await db.execute(text("select a from t where a > 99"))).all() == []
            assert [row.b for row in await db.execute(text("select b from t order by a"))] == ["seven", "y", "y", "z"]
            streamed = await db.stream(text("select a from t order by a"))
            assert [row.a async for row in streamed] == [7, 8, 9, 10]
    finally:
        await engine.dispose()


async def test_failed_and_abandoned_writes_leave_no_open_transaction(tmp_path):
    path = tmp_path / "undo.db"
    engine = _engine(path, pool_size=1, max_overflow=0)
    try:
        async with engine.begin() as db:
            await db.execute(text("create table t (a integer primary key)"))
        async with engine.connect() as db:
            await db.execute(text("insert into t values (1)"))
        assert _stored(path) == []
        with pytest.raises(IntegrityError):
            async with engine.begin() as db:
                await db.execute(text("insert into t values (2)"))
                await db.execute(text("insert into t values (2)"))
        assert _stored(path) == []
        async with engine.begin() as db:
            await db.execute(text("insert into t values (3)"))
        assert _stored(path) == [3]
    finally:
        await engine.dispose()


async def test_cancelled_write_does_not_hold_the_database(tmp_path):
    path = tmp_path / "cancel.db"
    engine = _engine(path, pool_size=1, max_overflow=0)
    started = asyncio.Event()

    async def abandoned() -> None:
        async with engine.begin() as db:
            await db.execute(text("insert into t values (1)"))
            started.set()
            await db.execute(text(_COUNT_TO.format(3_000_000)))

    try:
        async with engine.begin() as db:
            await db.execute(text("create table t (a integer primary key)"))
        task = asyncio.create_task(abandoned())
        await started.wait()
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(20):
            async with engine.begin() as db:
                await db.execute(text("insert into t values (2)"))
        assert _stored(path) == [2]
    finally:
        await engine.dispose()
