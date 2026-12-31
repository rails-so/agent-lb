from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import and_, case, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import HttpBridgeSessionState
from app.db.session import sqlite_writer_section
from app.db.session_models import HttpBridgeSessionAlias, HttpBridgeSessionRecord
from app.modules.proxy.durable_bridge_renewal import DurableBridgeRenewal, renewal_statement
from app.modules.proxy.durable_bridge_snapshot import DurableBridgeSessionSnapshot, _to_snapshot, _to_snapshot_required

_ANONYMOUS_API_KEY_SCOPE = "__anonymous__"
REQUIRED_DURABLE_BRIDGE_TABLES = (
    "http_bridge_sessions",
    "http_bridge_session_aliases",
)
_PURGE_BATCH_SIZE = 500
_ALIAS_TOUCH_INTERVAL = timedelta(days=1)


def durable_bridge_api_key_scope(api_key_id: str | None) -> str:
    if api_key_id is None:
        return _ANONYMOUS_API_KEY_SCOPE
    stripped = api_key_id.strip()
    return stripped or _ANONYMOUS_API_KEY_SCOPE


def durable_bridge_hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


class DurableBridgeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _commit_writer_section(self) -> None:
        async with sqlite_writer_section(self._session):
            await self._session.commit()

    async def get_session(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = select(HttpBridgeSessionRecord).where(
            HttpBridgeSessionRecord.session_key_kind == session_key_kind,
            HttpBridgeSessionRecord.session_key_hash == durable_bridge_hash(session_key_value),
            HttpBridgeSessionRecord.api_key_scope == api_key_scope,
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def resolve_alias(
        self,
        *,
        alias_kind: str,
        alias_value: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        """Find the session of an alias. The use is recorded once a day, for the cleanup."""
        statement = (
            select(HttpBridgeSessionRecord, HttpBridgeSessionAlias.id, HttpBridgeSessionAlias.updated_at)
            .join(HttpBridgeSessionAlias, HttpBridgeSessionAlias.session_id == HttpBridgeSessionRecord.id)
            .where(
                HttpBridgeSessionAlias.alias_kind == alias_kind,
                HttpBridgeSessionAlias.alias_hash == durable_bridge_hash(alias_value),
                HttpBridgeSessionAlias.api_key_scope == api_key_scope,
            )
            .limit(1)
        )
        found = (await self._session.execute(statement)).one_or_none()
        if found is None:
            return None
        row, alias_id, used_at = found
        snapshot = _to_snapshot(row)
        now = utcnow()
        if now - to_utc_naive(used_at) >= _ALIAS_TOUCH_INTERVAL:
            touch = update(HttpBridgeSessionAlias).where(HttpBridgeSessionAlias.id == alias_id)
            async with sqlite_writer_section(self._session):
                await self._session.execute(touch.values(updated_at=now))
                await self._session.commit()
        return snapshot

    async def find_session_by_latest_turn_state(
        self,
        *,
        turn_state: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.latest_turn_state == turn_state,
                HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                HttpBridgeSessionRecord.state.in_((HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)),
            )
            .order_by(
                case((HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE, 0), else_=1),
                HttpBridgeSessionRecord.last_seen_at.desc(),
                HttpBridgeSessionRecord.updated_at.desc(),
            )
            .limit(1)
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def find_session_by_latest_response_id(
        self,
        *,
        response_id: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.latest_response_id == response_id,
                HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                HttpBridgeSessionRecord.state.in_((HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)),
            )
            .order_by(
                case((HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE, 0), else_=1),
                HttpBridgeSessionRecord.last_seen_at.desc(),
                HttpBridgeSessionRecord.updated_at.desc(),
            )
            .limit(1)
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def claim_session(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        instance_id: str,
        lease_ttl_seconds: float,
        account_id: str | None,
        model: str | None,
        service_tier: str | None,
        latest_turn_state: str | None,
        latest_response_id: str | None,
        allow_takeover: bool,
    ) -> DurableBridgeSessionSnapshot:
        session_key_hash = durable_bridge_hash(session_key_value)
        for attempt in range(2):
            async with sqlite_writer_section(self._session):
                now = utcnow()
                lease_expires_at = now + timedelta(seconds=max(1.0, lease_ttl_seconds))
                row = await self._session.execute(
                    select(HttpBridgeSessionRecord)
                    .where(
                        HttpBridgeSessionRecord.session_key_kind == session_key_kind,
                        HttpBridgeSessionRecord.session_key_hash == session_key_hash,
                        HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                    )
                    .with_for_update()
                )
                existing = row.scalar_one_or_none()
                if existing is None:
                    record = HttpBridgeSessionRecord(
                        session_key_kind=session_key_kind,
                        session_key_value=session_key_value,
                        session_key_hash=session_key_hash,
                        api_key_scope=api_key_scope,
                        owner_instance_id=instance_id,
                        owner_epoch=1,
                        lease_expires_at=lease_expires_at,
                        state=HttpBridgeSessionState.ACTIVE,
                        account_id=account_id,
                        model=model,
                        service_tier=service_tier,
                        latest_turn_state=latest_turn_state,
                        latest_response_id=latest_response_id,
                        last_seen_at=now,
                        closed_at=None,
                    )
                    self._session.add(record)
                    try:
                        return await self._commit_claim(record)
                    except IntegrityError:
                        await self._session.rollback()
                        if attempt == 0:
                            continue
                        raise

                state_allows_takeover = existing.state in {
                    HttpBridgeSessionState.DRAINING,
                    HttpBridgeSessionState.CLOSED,
                }
                previous_state = existing.state
                account_changed = existing.account_id != account_id
                owner_changed = existing.owner_instance_id != instance_id
                if owner_changed:
                    lease_expired = existing.lease_expires_at is None or to_utc_naive(existing.lease_expires_at) <= now
                    if not allow_takeover and not lease_expired and not state_allows_takeover:
                        return _to_snapshot_required(existing)

                existing.owner_instance_id = instance_id
                existing.owner_epoch += 1
                existing.lease_expires_at = lease_expires_at
                existing.state = HttpBridgeSessionState.ACTIVE
                if account_changed:
                    await self._clear_aliases_for_session(existing.id)
                existing.account_id = account_id
                existing.model = model
                existing.service_tier = service_tier
                if account_changed:
                    existing.latest_turn_state = latest_turn_state
                    existing.latest_response_id = latest_response_id
                    existing.latest_input_item_count = None
                    existing.latest_input_full_fingerprint = None
                elif owner_changed:
                    if latest_turn_state is not None or previous_state == HttpBridgeSessionState.CLOSED:
                        existing.latest_turn_state = latest_turn_state
                    if latest_response_id is not None or previous_state == HttpBridgeSessionState.CLOSED:
                        existing.latest_response_id = latest_response_id
                        existing.latest_input_item_count = None
                        existing.latest_input_full_fingerprint = None
                else:
                    if latest_turn_state is not None:
                        existing.latest_turn_state = latest_turn_state
                    if latest_response_id is not None:
                        existing.latest_response_id = latest_response_id
                        existing.latest_input_item_count = None
                        existing.latest_input_full_fingerprint = None
                existing.last_seen_at = now
                existing.closed_at = None
                return await self._commit_claim(existing)
        raise RuntimeError("Failed to claim durable bridge session after retry")

    async def _commit_claim(self, record: HttpBridgeSessionRecord) -> DurableBridgeSessionSnapshot:
        """Read the row before the commit. A read after it could wait for a connection while holding the writer lock."""
        await self._session.flush()
        await self._session.refresh(record)
        snapshot = _to_snapshot_required(record)
        await self._session.commit()
        return snapshot

    async def renew_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        lease_ttl_seconds: float,
        latest_turn_state: str | None = None,
        latest_response_id: str | None = None,
        latest_input_item_count: int | None = None,
        latest_input_full_fingerprint: str | None = None,
        state: HttpBridgeSessionState | None = None,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = renewal_statement(
            session_id=session_id,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
            lease_ttl_seconds=lease_ttl_seconds,
            latest_turn_state=latest_turn_state,
            latest_response_id=latest_response_id,
            latest_input_item_count=latest_input_item_count,
            latest_input_full_fingerprint=latest_input_full_fingerprint,
            state=state,
        )
        async with sqlite_writer_section(self._session):
            result = await self._session.execute(statement.returning(HttpBridgeSessionRecord))
            snapshot = _to_snapshot(result.scalar_one_or_none())
            await self._session.commit()
        if snapshot is not None:
            return snapshot
        return _to_snapshot(await self._session.get(HttpBridgeSessionRecord, session_id))

    async def release_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        draining: bool,
    ) -> DurableBridgeSessionSnapshot | None:
        async with sqlite_writer_section(self._session):
            row = await self._session.get(
                HttpBridgeSessionRecord, session_id, populate_existing=True, with_for_update=True
            )
            if row is None:
                return None
            if row.owner_instance_id != instance_id or row.owner_epoch != owner_epoch:
                return _to_snapshot(row)
            now = utcnow()
            row.owner_instance_id = None
            row.lease_expires_at = now
            row.last_seen_at = now
            row.state = HttpBridgeSessionState.DRAINING if draining else HttpBridgeSessionState.CLOSED
            row.closed_at = None if draining else now
            await self._session.commit()
        await self._session.refresh(row)
        return _to_snapshot(row)

    async def mark_owner_draining(self, *, instance_id: str) -> int:
        result = await self._session.execute(
            select(HttpBridgeSessionRecord).where(
                HttpBridgeSessionRecord.owner_instance_id == instance_id,
                HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE,
            )
        )
        rows = list(result.scalars().all())
        now = utcnow()
        for row in rows:
            row.state = HttpBridgeSessionState.DRAINING
            row.last_seen_at = now
        await self._commit_writer_section()
        return len(rows)

    async def purge_expired(self, *, closed_before: datetime, unused_before: datetime) -> int:
        """Remove closed sessions, and sessions and aliases that nobody has used for the longer time.

        The database removes the aliases of a removed session.
        """
        session = HttpBridgeSessionRecord
        closed = and_(session.state == HttpBridgeSessionState.CLOSED, session.last_seen_at < closed_before)
        unused = and_(
            session.last_seen_at < unused_before,
            func.coalesce(session.lease_expires_at, session.last_seen_at) < unused_before,
        )
        deleted = await self._purge(session, or_(closed, unused))
        await self._purge(HttpBridgeSessionAlias, HttpBridgeSessionAlias.updated_at < unused_before)
        return deleted

    async def _purge(
        self, model: type[HttpBridgeSessionRecord] | type[HttpBridgeSessionAlias], expired: ColumnElement[bool]
    ) -> int:
        deleted = 0
        batch = select(model.id).where(expired).limit(_PURGE_BATCH_SIZE)
        while ids := list((await self._session.execute(batch)).scalars()):
            async with sqlite_writer_section(self._session):
                statement = delete(model).where(model.id.in_(ids), expired).returning(model.id)
                deleted += len((await self._session.execute(statement)).scalars().all())
                await self._session.commit()
        return deleted

    async def upsert_alias(
        self,
        *,
        session_id: str,
        alias_kind: str,
        alias_value: str,
        api_key_scope: str,
        renewal: DurableBridgeRenewal | None = None,
    ) -> None:
        dialect = self._session.get_bind().dialect.name
        values = {
            "session_id": session_id,
            "alias_kind": alias_kind,
            "alias_value": alias_value,
            "alias_hash": durable_bridge_hash(alias_value),
            "api_key_scope": api_key_scope,
        }
        if dialect == "postgresql":
            statement = (
                pg_insert(HttpBridgeSessionAlias)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[
                        HttpBridgeSessionAlias.alias_kind,
                        HttpBridgeSessionAlias.alias_hash,
                        HttpBridgeSessionAlias.api_key_scope,
                    ],
                    set_={
                        "session_id": session_id,
                        "alias_value": alias_value,
                        "updated_at": utcnow(),
                    },
                )
            )
        elif dialect == "sqlite":
            statement = (
                sqlite_insert(HttpBridgeSessionAlias)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[
                        HttpBridgeSessionAlias.alias_kind,
                        HttpBridgeSessionAlias.alias_hash,
                        HttpBridgeSessionAlias.api_key_scope,
                    ],
                    set_={
                        "session_id": session_id,
                        "alias_value": alias_value,
                        "updated_at": utcnow(),
                    },
                )
            )
        else:
            raise RuntimeError(f"DurableBridgeRepository alias upsert unsupported for dialect={dialect!r}")
        async with sqlite_writer_section(self._session):
            if renewal is not None:
                await self._session.execute(renewal_statement(session_id=session_id, **renewal))
            await self._session.execute(statement)
            await self._session.commit()

    async def _clear_aliases_for_session(self, session_id: str) -> None:
        await self._session.execute(
            delete(HttpBridgeSessionAlias).where(HttpBridgeSessionAlias.session_id == session_id)
        )


async def missing_durable_bridge_tables(session: AsyncSession) -> tuple[str, ...]:
    dialect = session.get_bind().dialect.name
    expected = set(REQUIRED_DURABLE_BRIDGE_TABLES)
    if dialect == "sqlite":
        result = await session.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name IN ('http_bridge_sessions', 'http_bridge_session_aliases')"
            )
        )
    else:
        result = await session.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' "
                "AND table_name IN ('http_bridge_sessions', 'http_bridge_session_aliases')"
            )
        )
    present = {str(row[0]) for row in result.fetchall()}
    return tuple(sorted(expected - present))
