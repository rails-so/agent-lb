from __future__ import annotations

import json
import secrets
from dataclasses import fields as dataclass_fields
from datetime import datetime
from hashlib import sha256

from app.core.utils.time import to_utc_naive
from app.db.request_models import ApiKey, ApiKeyLimit, LimitType, LimitWindow
from app.modules.api_keys.limit_windows import advance_limit_reset, next_limit_reset
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.schemas import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyResponse,
    ApiKeyUpdateRequest,
    ApiKeyUsageSummaryResponse,
    LimitRuleCreate,
    LimitRuleResponse,
)
from app.modules.api_keys.service_data import (
    _SUPPORTED_REASONING_EFFORTS,
    _SUPPORTED_SERVICE_TIERS,
    _SUPPORTED_TRAFFIC_CLASSES,
    TRAFFIC_CLASS_FOREGROUND,
    ApiKeyData,
    ApiKeyInvalidError,
    ApiKeyValidationError,
    PooledCreditData,
)


def _normalize_name(name: str) -> str:
    normalized = name.strip()
    if not normalized:
        raise ApiKeyValidationError("API key name is required")
    return normalized


def _generate_plain_key() -> str:
    return f"sk-clb-{secrets.token_urlsafe(32)}"


def _hash_key(plain_key: str) -> str:
    return sha256(plain_key.encode("utf-8")).hexdigest()


def _serialize_allowed_models(allowed_models: list[str] | None) -> str | None:
    if allowed_models is None:
        return None
    return json.dumps(allowed_models)


def _deserialize_allowed_models(payload: str | None) -> list[str] | None:
    if payload is None:
        return None
    parsed = json.loads(payload)
    if not isinstance(parsed, list):
        return None
    return [value.strip() for value in parsed if isinstance(value, str) and value.strip()]


def _normalize_allowed_models(allowed_models: list[str] | None) -> list[str] | None:
    if allowed_models is None:
        return None
    return [model.strip() for model in allowed_models if model and model.strip()]


def _normalize_assigned_account_ids(account_ids: list[str] | None) -> list[str]:
    if not account_ids:
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for account_id in account_ids:
        value = account_id.strip()
        if not value or value in seen:
            continue
        normalized.append(value)
        seen.add(value)
    return normalized


def _normalize_model_slug(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    return normalized


def _normalize_expires_at(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return to_utc_naive(value)


def _normalize_reasoning_effort(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if normalized not in _SUPPORTED_REASONING_EFFORTS:
        options = ", ".join(sorted(_SUPPORTED_REASONING_EFFORTS))
        raise ApiKeyValidationError(f"Unsupported enforced reasoning effort '{normalized}'. Expected one of: {options}")
    return normalized


def _normalize_reasoning_effort_lenient(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if normalized in _SUPPORTED_REASONING_EFFORTS:
        return normalized
    return None


def _normalize_service_tier(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if normalized == "fast":
        normalized = "priority"
    if normalized not in _SUPPORTED_SERVICE_TIERS:
        options = ", ".join(sorted(_SUPPORTED_SERVICE_TIERS | {"fast"}))
        raise ApiKeyValidationError(f"Unsupported enforced service tier '{normalized}'. Expected one of: {options}")
    return normalized


def _normalize_service_tier_lenient(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if normalized == "fast":
        return "priority"
    if normalized in _SUPPORTED_SERVICE_TIERS:
        return normalized
    return None


def _normalize_traffic_class(value: str | None) -> str:
    normalized = (value or TRAFFIC_CLASS_FOREGROUND).strip().lower()
    if normalized not in _SUPPORTED_TRAFFIC_CLASSES:
        options = ", ".join(sorted(_SUPPORTED_TRAFFIC_CLASSES))
        raise ValueError(f"Unsupported traffic class '{normalized}'. Expected one of: {options}")
    return normalized


def _normalize_traffic_class_lenient(value: str | None) -> str:
    normalized = (value or TRAFFIC_CLASS_FOREGROUND).strip().lower()
    if normalized in _SUPPORTED_TRAFFIC_CLASSES:
        return normalized
    return TRAFFIC_CLASS_FOREGROUND


def _validate_model_enforcement(*, enforced_model: str | None, allowed_models: list[str] | None) -> None:
    if enforced_model is None or not allowed_models:
        return
    if enforced_model not in allowed_models:
        raise ApiKeyValidationError(
            "enforced_model must be present in allowed_models when allowed_models is configured"
        )


def _resolve_limit_rules(payload: ApiKeyCreateRequest | ApiKeyUpdateRequest) -> list[LimitRuleCreate]:
    if payload.limits is not None:
        return list(payload.limits)
    if "weekly_token_limit" in payload.model_fields_set and payload.weekly_token_limit is not None:
        return [
            LimitRuleCreate(
                limit_type="total_tokens",
                limit_window="weekly",
                max_value=payload.weekly_token_limit,
            )
        ]
    return []


def _to_limit_rule_response(limit: ApiKeyLimit) -> LimitRuleResponse:
    return LimitRuleResponse(
        id=limit.id,
        limit_type=limit.limit_type.value,
        limit_window=limit.limit_window.value,
        max_value=limit.max_value,
        current_value=limit.current_value,
        model_filter=limit.model_filter,
        reset_at=limit.reset_at,
    )


def _ensure_valid_api_key_row(row: ApiKey | None) -> ApiKey:
    if row is None or not row.is_active:
        raise ApiKeyInvalidError("Invalid API key")
    return row


async def _lazy_reset_expired_limits(
    repository: ApiKeysRepository,
    limits: list[ApiKeyLimit],
    *,
    now: datetime,
) -> bool:
    reset_performed = False
    for limit in limits:
        if limit.reset_at >= now:
            continue
        new_reset_at = advance_limit_reset(limit.reset_at, now, limit.limit_window)
        await repository.reset_limit(
            limit.id,
            expected_reset_at=limit.reset_at,
            new_reset_at=new_reset_at,
        )
        reset_performed = True
    return reset_performed


def _to_api_key_data(row: ApiKey) -> ApiKeyData:
    limits = [_to_limit_rule_response(limit) for limit in row.limits] if row.limits else []
    account_assignments = getattr(row, "account_assignments", [])
    return ApiKeyData(
        id=row.id,
        name=row.name,
        key_prefix=row.key_prefix,
        allowed_models=_deserialize_allowed_models(row.allowed_models),
        apply_to_codex_model=getattr(row, "apply_to_codex_model", False),
        enforced_model=_normalize_model_slug(row.enforced_model),
        enforced_reasoning_effort=_normalize_reasoning_effort_lenient(row.enforced_reasoning_effort),
        enforced_service_tier=_normalize_service_tier_lenient(row.enforced_service_tier),
        traffic_class=_normalize_traffic_class_lenient(getattr(row, "traffic_class", TRAFFIC_CLASS_FOREGROUND)),
        expires_at=row.expires_at,
        is_active=row.is_active,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        limits=limits,
        account_assignment_scope_enabled=getattr(row, "account_assignment_scope_enabled", False),
        assigned_account_ids=[assignment.account_id for assignment in account_assignments],
        member_id=getattr(row, "member_id", None),
    )


def _to_api_key_response(
    row: ApiKey,
    *,
    usage_summary: ApiKeyUsageSummaryResponse | None = None,
    pooled_credits: PooledCreditData | None = None,
) -> ApiKeyResponse:
    data = _to_api_key_data(row)
    values: dict[str, object] = {field.name: getattr(data, field.name) for field in dataclass_fields(data)}
    values["usage_summary"] = usage_summary
    values["pooled_remaining_percent_primary"] = pooled_credits.remaining_percent_primary if pooled_credits else None
    values["pooled_remaining_percent_secondary"] = (
        pooled_credits.remaining_percent_secondary if pooled_credits else None
    )
    values["pooled_capacity_credits_primary"] = pooled_credits.capacity_credits_primary if pooled_credits else 0.0
    return ApiKeyResponse.model_validate(values)


def _to_api_key_create_response(row: ApiKey, key: str) -> ApiKeyCreateResponse:
    data = _to_api_key_data(row)
    values: dict[str, object] = {field.name: getattr(data, field.name) for field in dataclass_fields(data)}
    values["key"] = key
    return ApiKeyCreateResponse.model_validate(values)


def _limit_input_to_row(
    li: LimitRuleCreate,
    key_id: str,
    now: datetime,
    *,
    current_value: int = 0,
    reset_at: datetime | None = None,
) -> ApiKeyLimit:
    window = LimitWindow(li.limit_window)
    if li.limit_type == LimitType.CREDITS.value and li.model_filter is not None:
        raise ApiKeyValidationError("credits limits do not support model_filter")
    return ApiKeyLimit(
        api_key_id=key_id,
        limit_type=LimitType(li.limit_type),
        limit_window=window,
        max_value=li.max_value,
        current_value=current_value,
        model_filter=li.model_filter,
        reset_at=reset_at if reset_at is not None else next_limit_reset(now, window),
    )


def _build_limit_rows_for_update(
    *,
    key_id: str,
    now: datetime,
    submitted_limits: list[LimitRuleCreate],
    existing_limits: list[ApiKeyLimit],
    reset_usage: bool,
) -> list[ApiKeyLimit]:
    existing_by_key = {_limit_identity_from_row(limit): limit for limit in existing_limits}
    submitted_by_key = {_limit_identity_from_input(limit): limit for limit in submitted_limits}
    if len(submitted_by_key) != len(submitted_limits):
        raise ApiKeyValidationError("Duplicate limit rules are not allowed")

    rows: list[ApiKeyLimit] = []
    for submitted in submitted_limits:
        identity = _limit_identity_from_input(submitted)
        matched = existing_by_key.get(identity)
        if matched is None or reset_usage:
            rows.append(_limit_input_to_row(submitted, key_id, now))
            continue
        rows.append(
            _limit_input_to_row(
                submitted,
                key_id,
                now,
                current_value=matched.current_value,
                reset_at=matched.reset_at,
            )
        )
    return rows


def _build_reset_limit_rows(
    *,
    key_id: str,
    now: datetime,
    existing_limits: list[ApiKeyLimit],
) -> list[ApiKeyLimit]:
    return [
        ApiKeyLimit(
            api_key_id=key_id,
            limit_type=existing.limit_type,
            limit_window=existing.limit_window,
            max_value=existing.max_value,
            current_value=0,
            model_filter=existing.model_filter,
            reset_at=next_limit_reset(now, existing.limit_window),
        )
        for existing in existing_limits
    ]


def _limit_identity_from_input(limit: LimitRuleCreate) -> tuple[str, str, str | None]:
    return (limit.limit_type, limit.limit_window, limit.model_filter)


def _limit_identity_from_row(limit: ApiKeyLimit) -> tuple[str, str, str | None]:
    return (limit.limit_type.value, limit.limit_window.value, limit.model_filter)
