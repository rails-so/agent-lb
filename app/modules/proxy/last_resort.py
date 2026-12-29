from __future__ import annotations

import time
from collections.abc import Collection, Iterable, Mapping

from app.core.balancer.tiers import reserve_floors
from app.core.providers import normalize_provider_name
from app.core.utils.time import naive_utc_to_epoch
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.modules.proxy.out_of_use import cannot_serve, is_out_of_use, out_of_use_since, withheld_providers
from app.modules.proxy.reserve_floor import MAX_READING_AGE_SECONDS

OUT_OF_USE_LIMIT_SECONDS = 24 * 3600
_RECHECK_SECONDS = 60

_Reading = UsageHistory | AdditionalUsageHistory
WeeklyReadings = Mapping[str, UsageHistory] | Mapping[str, _Reading]


def floored_ids(accounts: Iterable[Account]) -> list[str]:
    floors = reserve_floors()
    return [account.id for account in accounts if account.id in floors] if floors else []


def _is_fresh(reading: _Reading | None, now: float) -> bool:
    return reading is not None and now - naive_utc_to_epoch(reading.recorded_at) <= MAX_READING_AGE_SECONDS


def _holds_the_reserve(account: Account, reading: _Reading | None, since: Mapping[str, float], now: float) -> bool:
    if account.status == AccountStatus.PAUSED:
        return False
    fresh = _is_fresh(reading, now)
    if is_out_of_use(account, now) and (cannot_serve(account) or not fresh):
        return now - since.get(account.id, now) <= OUT_OF_USE_LIMIT_SECONDS
    if reading is None or not fresh or reading.used_percent is None or float(reading.used_percent) < 100.0:
        return True
    return reading.reset_at is not None and reading.reset_at <= now


def holding_providers(
    accounts: Iterable[Account], weekly: WeeklyReadings, *, now: float | None = None
) -> dict[str, int | None]:
    current = time.time() if now is None else now
    floors = reserve_floors()
    since = out_of_use_since()
    retry_at: dict[str, int | None] = {}
    for account in accounts:
        reading = weekly.get(account.id)
        if account.id in floors or not _holds_the_reserve(account, reading, since, current):
            continue
        provider = normalize_provider_name(account.provider)
        retry_at.setdefault(provider, None)
        if not cannot_serve(account) and not _is_fresh(reading, current):
            retry_at[provider] = int(current) + _RECHECK_SECONDS
    return retry_at


def held_reserves(
    accounts: Collection[Account], weekly: WeeklyReadings, *, now: float | None = None
) -> dict[str, int | None]:
    floored = set(floored_ids(accounts))
    if not floored:
        return {}
    withheld = withheld_providers()
    retry_at = holding_providers(accounts, weekly, now=now)
    return {
        account.id: retry_at.get(provider)
        for account in accounts
        if account.id in floored
        and (
            (provider := normalize_provider_name(account.provider)) in retry_at
            or withheld is None
            or provider in withheld
        )
    }
