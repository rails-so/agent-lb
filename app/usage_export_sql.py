from __future__ import annotations

from typing import Any

READ_OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=120000 -c random_page_cost=1.1"


def rows(cursor: Any, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cursor.execute(sql, params or {})
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]
