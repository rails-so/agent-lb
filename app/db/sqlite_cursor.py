from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from sqlalchemy.dialects.sqlite.aiosqlite import (
    AsyncAdapt_aiosqlite_connection,
    AsyncAdapt_aiosqlite_dbapi,
)
from sqlalchemy.util.concurrency import await_only

type _Outcome = tuple[Any, list[Any], int | None, int]


def _run(connection: sqlite3.Connection, operation: str, parameters: Any) -> _Outcome:
    cursor = connection.cursor()
    if parameters is None:
        cursor.execute(operation)
    else:
        cursor.execute(operation, parameters)
    description = cursor.description
    rows = cursor.fetchall() if description else []
    outcome = (description, rows, cursor.lastrowid, cursor.rowcount)
    cursor.close()
    return outcome


def _run_many(connection: sqlite3.Connection, operation: str, parameters: Sequence[Any]) -> _Outcome:
    cursor = connection.cursor()
    cursor.executemany(operation, parameters)
    outcome = (None, [], cursor.lastrowid, cursor.rowcount)
    cursor.close()
    return outcome


class SingleTripCursor:
    __slots__ = ("_connection", "_rows", "arraysize", "description", "lastrowid", "rowcount")

    server_side = False

    def __init__(self, connection: SingleTripConnection) -> None:
        self._connection = connection
        self._rows: deque[Any] = deque()
        self.arraysize = 1
        self.description: Any = None
        self.lastrowid: int | None = -1
        self.rowcount = -1

    def execute(self, operation: Any, parameters: Any = None) -> None:
        self._store(self._connection.in_thread(_run, operation, parameters))

    def executemany(self, operation: Any, seq_of_parameters: Any) -> None:
        self._store(self._connection.in_thread(_run_many, operation, seq_of_parameters))

    def _store(self, outcome: _Outcome) -> None:
        description, rows, lastrowid, rowcount = outcome
        self.description = description or None
        self._rows = deque(rows)
        self.lastrowid = -1 if description else lastrowid
        self.rowcount = -1 if description else rowcount

    def setinputsizes(self, *inputsizes: Any) -> None:
        return None

    def __iter__(self) -> Iterator[Any]:
        while self._rows:
            yield self._rows.popleft()

    def fetchone(self) -> Any:
        return self._rows.popleft() if self._rows else None

    def fetchmany(self, size: int | None = None) -> list[Any]:
        wanted = self.arraysize if size is None else size
        return [self._rows.popleft() for _ in range(min(wanted, len(self._rows)))]

    def fetchall(self) -> list[Any]:
        rows = list(self._rows)
        self._rows.clear()
        return rows

    async def _async_soft_close(self) -> None:
        return None

    def close(self) -> None:
        self._rows.clear()


class SingleTripConnection(AsyncAdapt_aiosqlite_connection):
    __slots__ = ("_settled",)

    def __init__(self, dbapi: Any, connection: Any) -> None:
        super().__init__(dbapi, connection)
        self._settled = True

    def cursor(self, server_side: bool = False) -> Any:
        if server_side:
            self._settled = False
            return super().cursor(server_side=True)
        return SingleTripCursor(self)

    def in_thread(self, function: Callable[..., _Outcome], operation: Any, parameters: Any) -> _Outcome:
        settled, self._settled = self._settled, False
        try:
            outcome = await_only(self._connection._execute(function, self._connection._conn, operation, parameters))
        except Exception as error:
            self._settled = settled
            self._handle_exception(error)
        self._settled = settled
        return outcome

    def commit(self) -> None:
        if not self._outside_transaction():
            super().commit()

    def rollback(self) -> None:
        if not self._outside_transaction():
            super().rollback()

    def _outside_transaction(self) -> bool:
        raw = self._connection._connection
        return self._settled and raw is not None and not raw.in_transaction


class SingleTripDBAPI(AsyncAdapt_aiosqlite_dbapi):
    def connect(self, *args: Any, **kwargs: Any) -> AsyncAdapt_aiosqlite_connection:
        return SingleTripConnection(self, super().connect(*args, **kwargs)._connection)
