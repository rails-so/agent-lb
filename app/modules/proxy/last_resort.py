from __future__ import annotations

import time
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime

from app.core.balancer.tiers import reserve_floors
from app.core.providers import normalize_provider_name
from app.core.utils.time import naive_utc_to_epoch
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.modules.accounts.subscription_status import (
    CANCELED_SUBSCRIPTION_STATUS,
    is_subscription_usable,
    normalize_subscription_status,
)

SIGNED_OUT_LIMIT_SECONDS = 24 * 3600
MAX_READING_AGE_SECONDS = 1800
_SIGNED_OUT = frozenset({AccountStatus.REAUTH_REQUIRED, AccountStatus.EXCHANGE_UNCERTAIN, AccountStatus.DEACTIVATED})

WeeklyReadings = Mapping[str, UsageHistory] | Mapping[str, UsageHistory | AdditionalUsageHistory]


def floored_ids(accounts: Iterable[Account]) -> list[str]:
    floors = reserve_floors()
    return [account.id for account in accounts if account.id in floors] if floors else []


def _week_is_empty(reading: UsageHistory | AdditionalUsageHistory | None, now: float) -> bool:
    if reading is None or reading.used_percent is None or float(reading.used_percent) < 100.0:
        return False
    if now - naive_utc_to_epoch(reading.recorded_at) > MAX_READING_AGE_SECONDS:
        return False
    return reading.reset_at is None or reading.reset_at > now


def _holds_the_reserve(account: Account, reading: UsageHistory | AdditionalUsageHistory | None, now: float) -> bool:
    if account.status == AccountStatus.PAUSED:
        return False
    if account.status in _SIGNED_OUT or not is_subscription_usable(account):
        last_seen: datetime | None = reading.recorded_at if reading is not None else account.created_at
        if normalize_subscription_status(account.subscription_status) == CANCELED_SUBSCRIPTION_STATUS:
            canceled_at = account.subscription_last_verified_at
            last_seen = min(filter(None, (last_seen, canceled_at)), default=None)
        return last_seen is None or now - naive_utc_to_epoch(last_seen) <= SIGNED_OUT_LIMIT_SECONDS
    return not _week_is_empty(reading, now)


def held_reserve_ids(
    accounts: Collection[Account], weekly: WeeklyReadings, *, now: float | None = None
) -> frozenset[str]:
    current = time.time() if now is None else now
    floored = floored_ids(accounts)
    providers = {account.id: normalize_provider_name(account.provider) for account in accounts}
    holding = {
        providers[account.id]
        for account in accounts
        if floored and account.id not in floored and _holds_the_reserve(account, weekly.get(account.id), current)
    }
    return frozenset(account_id for account_id in floored if providers[account_id] in holding)
