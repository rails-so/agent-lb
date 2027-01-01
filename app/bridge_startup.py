from __future__ import annotations

import logging

from app.db.session import SessionLocal
from app.modules.proxy.durable_bridge_repository import missing_durable_bridge_tables

bridge_logger = logging.getLogger("app.main")


async def ensure_bridge_durable_schema_ready(settings) -> bool:
    if not settings.http_responses_session_bridge_enabled:
        return False
    session = SessionLocal()
    try:
        missing_tables = await missing_durable_bridge_tables(session)
    finally:
        await session.close()
    if not missing_tables:
        return True
    missing = ", ".join(missing_tables)
    if settings.database_migrations_fail_fast:
        raise RuntimeError(f"HTTP bridge durable schema is missing required tables: {missing}")
    bridge_logger.warning(
        "HTTP bridge durable schema is missing required tables but startup fail-fast is disabled",
        extra={"missing_tables": missing_tables},
    )
    return False
