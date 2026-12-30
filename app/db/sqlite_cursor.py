from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy.dialects.sqlite.aiosqlite import (
    AsyncAdapt_aiosqlite_connection,
    AsyncAdapt_aiosqlite_cursor,
    AsyncAdapt_aiosqlite_dbapi,
)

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


class SingleTripCursor(AsyncAdapt_aiosqlite_cursor):
    __slots__ = ()

    _adapt_connection: SingleTripConnection

    def execute(self, operation: Any, parameters: Any = None) -> Any:
        self._store(self._adapt_connection.in_thread(_run, operation, parameters))

    def executemany(self, operation: Any, seq_of_parameters: Any) -> Any:
        self._store(self._adapt_connection.in_thread(_run_many, operation, seq_of_parameters))

    def _store(self, outcome: _Outcome) -> None:
        description, rows, lastrowid, rowcount = outcome
        self.description = description or None
        if description:
            self._rows = deque(rows)
            self.lastrowid = self.rowcount = -1
        else:
            self.lastrowid = lastrowid
            self.rowcount = rowcount


class SingleTripConnection(AsyncAdapt_aiosqlite_connection):
    __slots__ = ("_settled",)

    def __init__(self, dbapi: Any, connection: Any) -> None:
        super().__init__(dbapi, connection)
        self._settled = True

    def cursor(self, server_side: bool = False) -> AsyncAdapt_aiosqlite_cursor:
        if server_side:
            self._settled = False
            return super().cursor(server_side=True)
        return SingleTripCursor(self)

    def in_thread(self, function: Callable[..., _Outcome], operation: Any, parameters: Any) -> _Outcome:
        settled, self._settled = self._settled, False
        try:
            outcome = self.await_(self._connection._execute(function, self._connection._conn, operation, parameters))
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
