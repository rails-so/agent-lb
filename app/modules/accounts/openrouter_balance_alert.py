from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers import normalize_provider_name
from app.core.scheduling.alert_state import load_json_state, save_json_state
from app.core.scheduling.leader_election import get_leader_election
from app.core.thread_delivery import deliver as deliver_thread_message
from app.core.utils.time import to_utc_naive
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.credits import (
    CREDITS_USAGE_WINDOW,
    OPENROUTER_PROVIDER_NAME,
    CreditsWindow,
    fetch_openrouter_credits,
)
from app.modules.accounts.openrouter_balance_eval import (
    CreditHistoryPoint,
    OpenRouterBalanceEvent,
    OpenRouterThresholds,
    account_display_label,
    account_state_key,
    evaluate_openrouter_account,
    record_event_delivery,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.pools.quota_warning_eval import utc_dt
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.usage.repository import UsageRepository

logger = logging.getLogger(__name__)

_SKIPPED_STATUSES = frozenset({AccountStatus.PAUSED, AccountStatus.DEACTIVATED})
_PACE_HISTORY_HOURS = 24


def load_openrouter_balance_state(path: Path) -> dict[str, Any]:
    loaded = load_json_state(path)
    accounts = loaded.get("accounts")
    return {"accounts": dict(accounts) if isinstance(accounts, dict) else {}}


def save_openrouter_balance_state(path: Path, state: dict[str, Any]) -> None:
    save_json_state(path, state)


def _default_deliver(target: str, message: str) -> bool:
    return deliver_thread_message(target, message, label="OpenRouter balance alert")


@dataclass(frozen=True, slots=True)
class _OpenRouterAccountTarget:
    id: str
    alias: str | None
    access_token_encrypted: bytes


def _eligible_openrouter_accounts(accounts: list[Account]) -> list[_OpenRouterAccountTarget]:
    return [
        _OpenRouterAccountTarget(
            id=account.id,
            alias=account.alias,
            access_token_encrypted=account.access_token_encrypted,
        )
        for account in accounts
        if normalize_provider_name(account.provider) == OPENROUTER_PROVIDER_NAME
        and account.status not in _SKIPPED_STATUSES
    ]


@dataclass(slots=True)
class OpenRouterBalanceAlertScheduler:
    interval_seconds: float
    target: str
    critical_target: str
    state_path: Path
    thresholds: OpenRouterThresholds
    enabled: bool
    deliver: Callable[[str, str], bool] = _default_deliver
    now: Callable[[], datetime] = field(default_factory=lambda: lambda: datetime.now(timezone.utc))
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self) -> None:
        if not self.enabled:
            logger.info("OpenRouter balance alert scheduler disabled")
            return
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.check_once()
            except Exception:
                logger.exception("OpenRouter balance alert pass failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def check_once(self) -> list[OpenRouterBalanceEvent]:
        if not self.enabled:
            return []
        if not await get_leader_election().try_acquire():
            return []
        async with self._lock:
            return await self._check_once_locked()

    async def _check_once_locked(self) -> list[OpenRouterBalanceEvent]:
        now_utc = utc_dt(self.now())
        state = load_openrouter_balance_state(self.state_path)
        prev_accounts: dict[str, Any] = dict(state.get("accounts", {}))

        async with get_background_session() as session:
            accounts = _eligible_openrouter_accounts(await AccountsRepository(session).list_accounts())
        if not accounts:
            return []

        encryptor = TokenEncryptor()
        readings: list[tuple[_OpenRouterAccountTarget, CreditsWindow | None]] = []
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as http_session:
            for account in accounts:
                try:
                    api_key = encryptor.decrypt(account.access_token_encrypted)
                except Exception:
                    logger.warning(
                        "openrouter_balance_decrypt_failed account=%s",
                        account_display_label(account.alias),
                    )
                    readings.append((account, None))
                    continue
                credits = await fetch_openrouter_credits(api_key, session=http_session)
                if credits is not None and not math.isfinite(credits.balance):
                    logger.warning(
                        "openrouter_balance_not_a_number account=%s",
                        account_display_label(account.alias),
                    )
                    credits = None
                readings.append((account, credits))

        since = to_utc_naive(now_utc - timedelta(hours=_PACE_HISTORY_HOURS))
        histories: dict[str, list[CreditHistoryPoint]] = {}
        recorded_any = False
        async with get_background_session() as session:
            usage_repo = UsageRepository(session)
            for account, credits in readings:
                if credits is None:
                    continue
                await usage_repo.add_entry(
                    account.id,
                    0.0,
                    provider=OPENROUTER_PROVIDER_NAME,
                    window=CREDITS_USAGE_WINDOW,
                    credits_has=True,
                    credits_unlimited=False,
                    credits_balance=credits.balance,
                    credits_cap=credits.cap,
                    credits_spent=credits.spent,
                )
                recorded_any = True
                rows = await usage_repo.history_since(
                    account.id,
                    window=CREDITS_USAGE_WINDOW,
                    since=since,
                )
                histories[account.id] = [
                    CreditHistoryPoint(
                        id=row.id,
                        recorded_at=row.recorded_at,
                        credits_balance=row.credits_balance,
                        credits_spent=row.credits_spent,
                    )
                    for row in rows
                ]
        if recorded_any:
            get_account_selection_cache().invalidate()

        next_accounts: dict[str, Any] = dict(prev_accounts)
        all_events: list[OpenRouterBalanceEvent] = []
        for account, credits in readings:
            key = account_state_key(account.id)
            label = account_display_label(account.alias)
            events, account_state = evaluate_openrouter_account(
                account_key=key,
                account_label=label,
                credits=credits,
                history=histories.get(account.id, ()),
                prev_state=prev_accounts.get(key),
                thresholds=self.thresholds,
                target=self.target,
                critical_target=self.critical_target,
            )
            for event in events:
                logger.warning(
                    "openrouter_balance_alert account=%s kind=%s balance=%s targets=%s message=%s",
                    event.account_label,
                    event.kind,
                    f"{event.balance:.2f}" if event.balance is not None else "unavailable",
                    ",".join(event.targets) or "-",
                    event.message,
                )
                delivered_targets: list[str] = []
                for target in event.targets:
                    try:
                        delivered = await asyncio.to_thread(self.deliver, target, event.message)
                    except Exception:
                        logger.exception(
                            "OpenRouter balance alert delivery raised account=%s target=%s",
                            event.account_label,
                            target,
                        )
                        delivered = False
                    if delivered:
                        delivered_targets.append(target)
                record_event_delivery(
                    account_state,
                    event,
                    delivered_targets,
                    primary_target=self.target,
                )
                all_events.append(event)
            next_accounts[key] = account_state

        next_state = {"accounts": next_accounts}
        if next_state != state:
            save_openrouter_balance_state(self.state_path, next_state)
        return all_events


def build_openrouter_balance_alert_scheduler() -> OpenRouterBalanceAlertScheduler:
    settings = get_settings()
    is_mirror = bool(settings.federation_peer_url)
    return OpenRouterBalanceAlertScheduler(
        interval_seconds=settings.openrouter_balance_alert_interval_seconds,
        target=settings.openrouter_balance_alert_target.strip(),
        critical_target=settings.openrouter_balance_alert_critical_target.strip(),
        state_path=settings.openrouter_balance_alert_state_path,
        thresholds=OpenRouterThresholds(
            low_usd=settings.openrouter_balance_alert_low_usd,
            critical_usd=settings.openrouter_balance_alert_critical_usd,
            exhausted_usd=settings.openrouter_balance_alert_exhausted_usd,
        ),
        enabled=settings.openrouter_balance_alert_enabled and not is_mirror,
    )
