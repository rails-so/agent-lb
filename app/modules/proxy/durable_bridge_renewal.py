from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import Update, update

from app.core.utils.time import utcnow
from app.db.models import HttpBridgeSessionState
from app.db.session_models import HttpBridgeSessionRecord


@dataclass(frozen=True, slots=True)
class DurableBridgeRenewal:
    owner_epoch: int
    lease_ttl_seconds: float
    latest_turn_state: str | None = None
    latest_response_id: str | None = None
    latest_input_item_count: int | None = None
    latest_input_full_fingerprint: str | None = None


def renewal_statement(session_id: str, renewal: DurableBridgeRenewal) -> Update:
    now = utcnow()
    values: dict[str, object] = {
        "lease_expires_at": now + timedelta(seconds=max(1.0, renewal.lease_ttl_seconds)),
        "last_seen_at": now,
    }
    if renewal.latest_turn_state is not None:
        values["latest_turn_state"] = renewal.latest_turn_state
    if renewal.latest_response_id is not None:
        values["latest_response_id"] = renewal.latest_response_id
    has_input = renewal.latest_input_item_count is not None and renewal.latest_input_full_fingerprint is not None
    if renewal.latest_response_id is not None or has_input:
        values["latest_input_item_count"] = renewal.latest_input_item_count if has_input else None
        values["latest_input_full_fingerprint"] = renewal.latest_input_full_fingerprint if has_input else None
    return (
        update(HttpBridgeSessionRecord)
        .where(
            HttpBridgeSessionRecord.id == session_id,
            HttpBridgeSessionRecord.owner_epoch == renewal.owner_epoch,
            HttpBridgeSessionRecord.state != HttpBridgeSessionState.CLOSED,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
