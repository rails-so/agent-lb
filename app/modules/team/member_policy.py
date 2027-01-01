from __future__ import annotations

import json
import re

from app.db.access_models import TeamMember, TeamMemberStatus
from app.modules.proxy.request_policy import resolve_model_alias, strip_model_alias_suffix
from app.modules.team.schemas import TeamPoolWindowResponse, TeamUsageWindowResponse
from app.modules.team.windows import TEAM_WINDOWS

_NEAR_CAP_RATIO = 0.8

GATE_OK = "ok"
GATE_NEAR_CAP = "near_cap"
GATE_OVER_CAP = "over_cap"
GATE_SUSPENDED = "suspended"


def cost_cap_for(member: TeamMember, window: str) -> float | None:
    if window == "day":
        return member.cost_cap_day_usd
    if window == "week":
        return member.cost_cap_week_usd
    if window == "month":
        return member.cost_cap_month_usd
    return None


def token_cap_for(member: TeamMember, window: str) -> int | None:
    if window == "day":
        return member.token_cap_day
    if window == "week":
        return member.token_cap_week
    if window == "month":
        return member.token_cap_month
    return None


def status_value(status: object) -> str:
    if isinstance(status, TeamMemberStatus):
        return status.value
    return str(status)


def compute_gate(
    member: TeamMember,
    usage: dict[str, TeamUsageWindowResponse],
    pool_windows: list[TeamPoolWindowResponse] | None = None,
) -> str:
    if status_value(member.status) == TeamMemberStatus.SUSPENDED.value:
        return GATE_SUSPENDED

    near = False
    for window in TEAM_WINDOWS:
        totals = usage.get(window)
        if totals is None:
            continue
        cost_cap = cost_cap_for(member, window)
        token_cap = token_cap_for(member, window)
        if cost_cap is not None and float(cost_cap) > 0:
            ratio = totals.cost_usd / float(cost_cap)
            if ratio >= 1.0:
                return GATE_OVER_CAP
            if ratio >= _NEAR_CAP_RATIO:
                near = True
        if token_cap is not None and int(token_cap) > 0:
            ratio = totals.tokens / int(token_cap)
            if ratio >= 1.0:
                return GATE_OVER_CAP
            if ratio >= _NEAR_CAP_RATIO:
                near = True
    for pool_window in pool_windows or []:
        if pool_window.used_percent >= pool_window.limit_percent:
            return GATE_OVER_CAP
        if pool_window.used_percent >= _NEAR_CAP_RATIO * pool_window.limit_percent:
            near = True
    return GATE_NEAR_CAP if near else GATE_OK


_MODEL_CONTEXT_SUFFIX = re.compile(r"(?:\[[^\]]*\]|-1m)$")


def _model_match_keys(model: str) -> set[str]:
    normalized = model.strip().lower()
    if not normalized:
        return set()
    keys = {normalized, _MODEL_CONTEXT_SUFFIX.sub("", normalized)}
    for key in tuple(keys):
        alias = resolve_model_alias(key)
        if alias:
            keys.add(alias.strip().lower())
        keys.add(strip_model_alias_suffix(key))
    keys.discard("")
    return keys


def serialize_allowed_models(models: list[str] | None) -> str | None:
    if not models:
        return None
    return json.dumps(models)


def deserialize_allowed_models(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, list):
        return None
    return [str(item) for item in parsed]


def model_is_allowed(model: str, allowed_models: list[str]) -> bool:
    allowed: set[str] = set()
    for entry in allowed_models:
        allowed |= _model_match_keys(entry)
    return bool(_model_match_keys(model) & allowed)
