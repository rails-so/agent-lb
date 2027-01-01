from __future__ import annotations

import json

from app.core.exceptions import DashboardBadRequestError
from app.db.models import DashboardSettings
from app.modules.settings.repository import SettingsRepository
from app.modules.settings.schemas import (
    MUTABLE_SETTINGS_FIELDS,
    AdditionalQuotaPolicy,
    DashboardSettingsResponse,
    DashboardSettingsUpdateRequest,
)
from app.modules.usage.additional_quota_keys import (
    canonicalize_additional_quota_key,
    get_additional_quota_definition,
    get_additional_quota_routing_policy,
    list_additional_quota_definitions,
)

_SPECIAL_UPDATE_FIELDS = frozenset(
    {
        "upstream_proxy_default_pool_id",
        "team_public_base_url",
        "single_account_id",
        "sticky_reallocation_budget_threshold_pct",
        "sticky_reallocation_primary_budget_threshold_pct",
        "additional_quota_routing_policies",
    }
)


def _to_response(row: DashboardSettings) -> DashboardSettingsResponse:
    routing_policies = _parse_additional_quota_routing_policies(row.additional_quota_routing_policies_json)
    additional_quota_policies = [
        AdditionalQuotaPolicy(
            quota_key=definition.quota_key,
            display_label=definition.display_label,
            routing_policy=get_additional_quota_routing_policy(
                definition.quota_key,
                overrides=routing_policies,
            ),
            model_ids=sorted(definition.model_ids),
        )
        for definition in list_additional_quota_definitions()
    ]
    values: dict[str, object] = {
        field_name: getattr(row, field_name)
        for field_name in MUTABLE_SETTINGS_FIELDS
        if field_name != "additional_quota_routing_policies"
    }
    values["totp_configured"] = row.totp_secret_encrypted is not None
    values["additional_quota_routing_policies"] = routing_policies
    values["additional_quota_policies"] = additional_quota_policies
    return DashboardSettingsResponse.model_validate(values)


class SettingsService:
    def __init__(self, repository: SettingsRepository) -> None:
        self._repository = repository

    async def get_settings(self) -> DashboardSettingsResponse:
        row = await self._repository.get_or_create()
        return _to_response(row)

    async def update_settings(self, payload: DashboardSettingsUpdateRequest) -> DashboardSettingsResponse:
        current = await self._repository.get_or_create()
        _require_configured_totp(payload, current)
        changes: dict[str, object] = {
            name: value
            for name, value in payload.model_dump(exclude_unset=True, exclude=_SPECIAL_UPDATE_FIELDS).items()
            if value is not None
        }
        changes |= _sticky_threshold_changes(payload, current)
        changes |= _nullable_string_changes(payload, current)
        changes |= _single_account_changes(payload, current)
        if payload.additional_quota_routing_policies is not None:
            changes["additional_quota_routing_policies_json"] = _dump_additional_quota_routing_policies(
                payload.additional_quota_routing_policies
            )
        return _to_response(await self._repository.update(changes))


def _require_configured_totp(payload: DashboardSettingsUpdateRequest, current: DashboardSettings) -> None:
    requested = payload.totp_required_on_login
    required = current.totp_required_on_login if requested is None else requested
    if required and current.totp_secret_encrypted is None:
        raise ValueError("Configure TOTP before enabling login enforcement")


def _sticky_threshold_changes(payload: DashboardSettingsUpdateRequest, current: DashboardSettings) -> dict[str, float]:
    legacy = payload.sticky_reallocation_budget_threshold_pct
    primary = payload.sticky_reallocation_primary_budget_threshold_pct
    stored = (
        current.sticky_reallocation_budget_threshold_pct,
        current.sticky_reallocation_primary_budget_threshold_pct,
    )
    if legacy is not None and primary is not None and legacy != primary and (legacy, primary) != stored:
        raise DashboardBadRequestError(
            "stickyReallocationBudgetThresholdPct and "
            "stickyReallocationPrimaryBudgetThresholdPct must match when both are provided",
            code="conflicting_sticky_reallocation_thresholds",
        )
    resolved = next(value for value in (primary, legacy, stored[1]) if value is not None)
    return {
        "sticky_reallocation_budget_threshold_pct": resolved if legacy is None else legacy,
        "sticky_reallocation_primary_budget_threshold_pct": resolved,
    }


def _nullable_string_changes(
    payload: DashboardSettingsUpdateRequest, current: DashboardSettings
) -> dict[str, str | None]:
    pool_source = payload if "upstream_proxy_default_pool_id" in payload.model_fields_set else current
    url_source = payload if "team_public_base_url" in payload.model_fields_set else current
    return {
        "upstream_proxy_default_pool_id": pool_source.upstream_proxy_default_pool_id or None,
        "team_public_base_url": url_source.team_public_base_url or None,
    }


def _single_account_changes(
    payload: DashboardSettingsUpdateRequest, current: DashboardSettings
) -> dict[str, str | None]:
    source = payload if "single_account_id" in payload.model_fields_set else current
    strategy = payload.routing_strategy or current.routing_strategy
    if source.single_account_id is None and strategy != "single_account":
        return {}
    return {"single_account_id": source.single_account_id}


_ROUTING_POLICIES = frozenset({"inherit", "normal", "burn_first", "preserve"})


def _normalize_additional_quota_key(raw_quota_key: str) -> str | None:
    canonical_key = canonicalize_additional_quota_key(quota_key=raw_quota_key, limit_name=raw_quota_key)
    if canonical_key is None:
        return None
    if get_additional_quota_definition(canonical_key) is None:
        return None
    return canonical_key


def _parse_additional_quota_routing_policies(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    policies: dict[str, str] = {}
    for quota_key, policy in parsed.items():
        if not isinstance(quota_key, str) or not isinstance(policy, str):
            continue
        normalized_quota_key = _normalize_additional_quota_key(quota_key)
        policy = policy.strip().lower()
        if normalized_quota_key and policy in _ROUTING_POLICIES:
            policies[normalized_quota_key] = policy
    return policies


def _dump_additional_quota_routing_policies(policies: dict[str, str]) -> str:
    normalized = {}
    for quota_key, policy in policies.items():
        if not isinstance(quota_key, str) or not isinstance(policy, str):
            continue
        normalized_quota_key = _normalize_additional_quota_key(quota_key)
        normalized_policy = policy.strip().lower()
        if normalized_quota_key is not None and normalized_policy in _ROUTING_POLICIES:
            normalized[normalized_quota_key] = normalized_policy
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))
