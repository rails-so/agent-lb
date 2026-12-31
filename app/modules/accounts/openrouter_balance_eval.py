from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from app.modules.accounts.credits import CreditsWindow
from app.modules.pools.quota_warning_eval import format_duration_plain, utc_dt

EventKind = Literal["low", "critical", "exhausted", "pace", "read_failure", "recovered"]

_LOG_SENTINEL = "_log"
_MIN_BURN_RATE_USD_PER_HOUR = 1e-4
_SPEND_DECREASE_EPSILON = 1e-6


@dataclass(frozen=True, slots=True)
class CreditHistoryPoint:
    id: int
    recorded_at: datetime
    credits_balance: float | None
    credits_spent: float | None


@dataclass(frozen=True, slots=True)
class OpenRouterThresholds:
    low_usd: float = 10.0
    critical_usd: float = 2.0
    exhausted_usd: float = 0.0
    pace_horizon_hours: float = 24.0
    pace_clear_hours: float = 36.0
    consecutive_failures_threshold: int = 2
    min_pace_span_seconds: float = 3600.0


@dataclass(frozen=True, slots=True)
class OpenRouterBalanceEvent:
    account_key: str
    account_label: str
    kind: EventKind
    targets: tuple[str, ...]
    message: str
    balance: float | None = None
    burn_rate_usd_per_hour: float | None = None
    eta_hours: float | None = None
    consecutive_failures: int = 0


def account_state_key(account_id: str) -> str:
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:16]


def account_display_label(alias: str | None) -> str:
    cleaned = (alias or "").strip()
    if not cleaned or cleaned.lower() == "openrouter":
        return "OpenRouter"
    return f"OpenRouter ({cleaned})"


def targets_for_kind(kind: EventKind, *, target: str, critical_target: str) -> tuple[str, ...]:
    primary = target.strip()
    critical = critical_target.strip()
    if kind in ("critical", "exhausted"):
        ordered = [item for item in (primary, critical) if item]
        return tuple(dict.fromkeys(ordered))
    return (primary,) if primary else ()


def compute_credit_burn_rate_usd_per_hour(
    rows: Sequence[CreditHistoryPoint],
    *,
    min_span_seconds: float = 300.0,
) -> float | None:
    if len(rows) < 2:
        return None
    ordered = sorted(rows, key=lambda item: (utc_dt(item.recorded_at), item.id))
    total_spent = 0.0
    total_seconds = 0.0
    for prev, curr in zip(ordered, ordered[1:], strict=False):
        dt = (utc_dt(curr.recorded_at) - utc_dt(prev.recorded_at)).total_seconds()
        if dt <= 0:
            continue
        if prev.credits_spent is not None and curr.credits_spent is not None:
            delta = float(curr.credits_spent) - float(prev.credits_spent)
            if delta < -_SPEND_DECREASE_EPSILON:
                total_spent = 0.0
                total_seconds = 0.0
                continue
            total_spent += max(0.0, delta)
            total_seconds += dt
        elif prev.credits_balance is not None and curr.credits_balance is not None:
            delta = float(prev.credits_balance) - float(curr.credits_balance)
            if delta < -_SPEND_DECREASE_EPSILON:
                continue
            total_spent += max(0.0, delta)
            total_seconds += dt
    if total_seconds < min_span_seconds:
        return None
    return round(max(0.0, (total_spent / total_seconds) * 3600.0), 4)


def _format_balance_message(
    *,
    label: str,
    kind: Literal["low", "critical", "exhausted"],
    balance: float,
    burn_rate: float | None,
    eta_hours: float | None,
) -> str:
    if kind == "exhausted":
        return f"{label} balance is exhausted: ${balance:.2f} left."
    if burn_rate is not None and eta_hours is not None and burn_rate >= _MIN_BURN_RATE_USD_PER_HOUR:
        eta_text = format_duration_plain(eta_hours * 3600.0)
        return f"{label} balance is {kind}: ${balance:.2f} left (about {eta_text} at ${burn_rate:.2f}/hr)."
    return f"{label} balance is {kind}: ${balance:.2f} left."


def _format_pace_message(*, label: str, balance: float, burn_rate: float, eta_hours: float) -> str:
    eta_text = format_duration_plain(eta_hours * 3600.0)
    return f"{label} balance (${balance:.2f} left) will run out in about {eta_text} at ${burn_rate:.2f}/hr."


def _parse_account_state(prev_state: Mapping[str, Any] | None) -> tuple[int, dict[str, list[str]], set[str], bool]:
    prev = prev_state if isinstance(prev_state, Mapping) else {}
    raw_failures = prev.get("consecutive_failures")
    consecutive_failures = int(raw_failures) if isinstance(raw_failures, int) and raw_failures > 0 else 0
    raw_delivered = prev.get("delivered")
    delivered: dict[str, list[str]] = {}
    if isinstance(raw_delivered, Mapping):
        for key, value in raw_delivered.items():
            if isinstance(value, list):
                delivered[str(key)] = [str(item) for item in value if isinstance(item, str)]
    raw_superseded = prev.get("superseded_tiers")
    superseded = (
        {str(item) for item in raw_superseded if isinstance(item, str)} if isinstance(raw_superseded, list) else set()
    )
    alerted_primary = bool(prev.get("alerted_primary", False))
    return consecutive_failures, delivered, superseded, alerted_primary


def _pending_for_kind(
    kind: EventKind,
    *,
    delivered: Mapping[str, Sequence[str]],
    target: str,
    critical_target: str,
) -> tuple[bool, tuple[str, ...]]:
    configured = targets_for_kind(kind, target=target, critical_target=critical_target)
    already = set(delivered.get(kind, ()))
    if configured:
        pending = tuple(item for item in configured if item not in already)
        return bool(pending), pending
    return (_LOG_SENTINEL not in already), ()


def evaluate_openrouter_account(
    *,
    account_key: str,
    account_label: str,
    credits: CreditsWindow | None,
    history: Sequence[CreditHistoryPoint],
    prev_state: Mapping[str, Any] | None,
    thresholds: OpenRouterThresholds,
    target: str,
    critical_target: str,
) -> tuple[list[OpenRouterBalanceEvent], dict[str, Any]]:
    consecutive_failures, delivered, superseded, alerted_primary = _parse_account_state(prev_state)
    events: list[OpenRouterBalanceEvent] = []

    if credits is None:
        consecutive_failures += 1
        if consecutive_failures >= thresholds.consecutive_failures_threshold:
            should_emit, pending = _pending_for_kind(
                "read_failure",
                delivered=delivered,
                target=target,
                critical_target=critical_target,
            )
            if should_emit:
                events.append(
                    OpenRouterBalanceEvent(
                        account_key=account_key,
                        account_label=account_label,
                        kind="read_failure",
                        targets=pending,
                        message=f"{account_label} balance check failed {consecutive_failures} times in a row.",
                        consecutive_failures=consecutive_failures,
                    )
                )
        next_state: dict[str, Any] = {
            "consecutive_failures": consecutive_failures,
            "delivered": delivered,
            "superseded_tiers": sorted(superseded),
            "alerted_primary": alerted_primary,
        }
        return events, next_state

    consecutive_failures = 0
    delivered.pop("read_failure", None)
    balance = float(credits.balance)

    tier: Literal["low", "critical", "exhausted"] | None
    if balance <= thresholds.exhausted_usd:
        tier = "exhausted"
    elif balance <= thresholds.critical_usd:
        tier = "critical"
    elif balance <= thresholds.low_usd:
        tier = "low"
    else:
        tier = None

    if balance > thresholds.exhausted_usd:
        delivered.pop("exhausted", None)
        superseded.discard("exhausted")
    if balance > thresholds.critical_usd:
        delivered.pop("critical", None)
        superseded.discard("critical")
    if balance > thresholds.low_usd:
        delivered.pop("low", None)
        superseded.discard("low")

    burn_rate = compute_credit_burn_rate_usd_per_hour(history, min_span_seconds=thresholds.min_pace_span_seconds)
    eta_hours: float | None = None
    if burn_rate is not None and burn_rate >= _MIN_BURN_RATE_USD_PER_HOUR and balance > thresholds.exhausted_usd:
        eta_hours = max(0.0, (balance - thresholds.exhausted_usd) / burn_rate)
    pace_limit = thresholds.pace_clear_hours if "pace" in delivered else thresholds.pace_horizon_hours
    pace_due = eta_hours is not None and eta_hours <= pace_limit
    if not pace_due and balance > thresholds.exhausted_usd:
        delivered.pop("pace", None)

    if tier is not None and tier not in superseded:
        should_emit, pending = _pending_for_kind(
            tier,
            delivered=delivered,
            target=target,
            critical_target=critical_target,
        )
        if should_emit:
            events.append(
                OpenRouterBalanceEvent(
                    account_key=account_key,
                    account_label=account_label,
                    kind=tier,
                    targets=pending,
                    message=_format_balance_message(
                        label=account_label,
                        kind=tier,
                        balance=balance,
                        burn_rate=burn_rate,
                        eta_hours=eta_hours,
                    ),
                    balance=balance,
                    burn_rate_usd_per_hour=burn_rate,
                    eta_hours=eta_hours,
                )
            )

    if pace_due and burn_rate is not None and eta_hours is not None:
        should_emit, pending = _pending_for_kind(
            "pace",
            delivered=delivered,
            target=target,
            critical_target=critical_target,
        )
        if should_emit:
            events.append(
                OpenRouterBalanceEvent(
                    account_key=account_key,
                    account_label=account_label,
                    kind="pace",
                    targets=pending,
                    message=_format_pace_message(
                        label=account_label,
                        balance=balance,
                        burn_rate=burn_rate,
                        eta_hours=eta_hours,
                    ),
                    balance=balance,
                    burn_rate_usd_per_hour=burn_rate,
                    eta_hours=eta_hours,
                )
            )

    if tier is None and not pace_due:
        delivered.pop("pace", None)
        if alerted_primary:
            should_emit, pending = _pending_for_kind(
                "recovered",
                delivered=delivered,
                target=target,
                critical_target=critical_target,
            )
            if should_emit:
                events.append(
                    OpenRouterBalanceEvent(
                        account_key=account_key,
                        account_label=account_label,
                        kind="recovered",
                        targets=pending,
                        message=f"{account_label} balance recovered: ${balance:.2f} left.",
                        balance=balance,
                    )
                )

    next_state = {
        "consecutive_failures": consecutive_failures,
        "delivered": delivered,
        "superseded_tiers": sorted(superseded),
        "alerted_primary": alerted_primary,
    }
    return events, next_state


def record_event_delivery(
    account_state: dict[str, Any],
    event: OpenRouterBalanceEvent,
    delivered_targets: Sequence[str],
    *,
    primary_target: str,
) -> None:
    primary = primary_target.strip()
    if event.kind == "recovered":
        if not event.targets or all(item in delivered_targets for item in event.targets):
            account_state["alerted_primary"] = False
            account_state["delivered"] = {}
            account_state["superseded_tiers"] = []
        return

    delivered = account_state.setdefault("delivered", {})
    existing = list(delivered.get(event.kind, []))
    if not event.targets:
        if _LOG_SENTINEL not in existing:
            existing.append(_LOG_SENTINEL)
        delivered[event.kind] = existing
        if not primary:
            account_state["alerted_primary"] = True
        progressed = True
    else:
        for item in delivered_targets:
            if item not in existing:
                existing.append(item)
            if primary and item == primary:
                account_state["alerted_primary"] = True
        if existing:
            delivered[event.kind] = existing
        progressed = bool(delivered_targets)

    if progressed:
        superseded = set(account_state.get("superseded_tiers") or [])
        if event.kind == "critical":
            superseded.add("low")
        elif event.kind == "exhausted":
            superseded.update({"low", "critical"})
        account_state["superseded_tiers"] = sorted(superseded)
