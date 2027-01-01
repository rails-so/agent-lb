from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.db.request_models import LimitType


@dataclass(frozen=True, slots=True)
class ReservationResult:
    success: bool
    limit_id: int
    current_value: int | None
    max_value: int | None
    reset_at: datetime | None


@dataclass(frozen=True, slots=True)
class UsageReservationItemData:
    limit_id: int
    limit_type: LimitType
    reserved_delta: int
    expected_reset_at: datetime
    actual_delta: int | None = None


@dataclass(frozen=True, slots=True)
class UsageReservationData:
    reservation_id: str
    api_key_id: str
    model: str
    status: str
    items: list[UsageReservationItemData]


@dataclass(frozen=True, slots=True)
class ApiKeyTrendBucket:
    bucket_epoch: int
    total_tokens: int
    total_cost_usd: float


_EXPIRED_LIMIT_RESET_BATCH_SIZE = 500


_STALE_USAGE_RESERVATION_RELEASE_BATCH_SIZE = 500
