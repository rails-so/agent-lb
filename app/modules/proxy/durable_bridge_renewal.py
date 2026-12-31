from __future__ import annotations

from datetime import timedelta
from typing import NotRequired, TypedDict

from sqlalchemy import Update, update

from app.core.utils.time import utcnow
from app.db.models import HttpBridgeSessionState
from app.db.session_models import HttpBridgeSessionRecord


class DurableBridgeRenewal(TypedDict):
    instance_id: str
    owner_epoch: int
    lease_ttl_seconds: float
    latest_turn_state: NotRequired[str]
    latest_response_id: NotRequired[str]
    latest_input_item_count: NotRequired[int | None]
    latest_input_full_fingerprint: NotRequired[str | None]


def renewal_statement(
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
) -> Update:
    now = utcnow()
    values: dict[str, object] = {
        "lease_expires_at": now + timedelta(seconds=max(1.0, lease_ttl_seconds)),
        "last_seen_at": now,
    }
    if latest_turn_state is not None:
        values["latest_turn_state"] = latest_turn_state
    if latest_response_id is not None:
        values["latest_response_id"] = latest_response_id
    has_input = latest_input_item_count is not None and latest_input_full_fingerprint is not None
    if latest_response_id is not None or has_input:
        values["latest_input_item_count"] = latest_input_item_count if has_input else None
        values["latest_input_full_fingerprint"] = latest_input_full_fingerprint if has_input else None
    if state is not None:
        values["state"] = state
    return (
        update(HttpBridgeSessionRecord)
        .where(
            HttpBridgeSessionRecord.id == session_id,
            HttpBridgeSessionRecord.owner_instance_id == instance_id,
            HttpBridgeSessionRecord.owner_epoch == owner_epoch,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
