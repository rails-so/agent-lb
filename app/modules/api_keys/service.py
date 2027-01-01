from __future__ import annotations

import uuid
from datetime import datetime

from app.core.auth.api_key_cache import get_api_key_cache
from app.core.cache.invalidation import NAMESPACE_API_KEY, get_cache_invalidation_poller
from app.core.utils.time import utcnow
from app.db.request_models import ApiKey, ApiKeyLimit
from app.modules.api_keys.key_validation import (
    _build_limit_rows_for_update,
    _build_reset_limit_rows,
    _deserialize_allowed_models,
    _ensure_valid_api_key_row,
    _generate_plain_key,
    _hash_key,
    _lazy_reset_expired_limits,
    _limit_input_to_row,
    _normalize_allowed_models,
    _normalize_assigned_account_ids,
    _normalize_expires_at,
    _normalize_model_slug,
    _normalize_name,
    _normalize_reasoning_effort,
    _normalize_service_tier,
    _normalize_traffic_class,
    _resolve_limit_rules,
    _serialize_allowed_models,
    _to_api_key_create_response,
    _to_api_key_data,
    _to_api_key_response,
    _validate_model_enforcement,
)
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.reservation_service import ApiKeyReservationService
from app.modules.api_keys.schemas import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyResponse,
    ApiKeyUpdateRequest,
)
from app.modules.api_keys.service_data import (
    ApiKeyData,
    ApiKeyInvalidError,
    ApiKeyNotFoundError,
    ApiKeyValidationError,
    MemberKeyScopeRequiredError,
    PooledCreditData,
)
from app.modules.api_keys.usage_calculations import _compute_pooled_credits
from app.modules.api_keys.usage_service import ApiKeyUsageService
from app.modules.usage.repository import UsageRepository


def _scalar_key_changes(payload: ApiKeyUpdateRequest) -> dict[str, object]:
    fields = payload.model_fields_set
    changes: dict[str, object] = {}
    if "apply_to_codex_model" in fields and payload.apply_to_codex_model is not None:
        changes["apply_to_codex_model"] = payload.apply_to_codex_model
    if "enforced_reasoning_effort" in fields:
        changes["enforced_reasoning_effort"] = _normalize_reasoning_effort(payload.enforced_reasoning_effort)
    if "enforced_service_tier" in fields:
        changes["enforced_service_tier"] = _normalize_service_tier(payload.enforced_service_tier)
    if "traffic_class" in fields:
        changes["traffic_class"] = _normalize_traffic_class(payload.traffic_class)
    if "expires_at" in fields:
        changes["expires_at"] = _normalize_expires_at(payload.expires_at)
    if "is_active" in fields and payload.is_active is not None:
        changes["is_active"] = payload.is_active
    return changes


def _model_policy_changes(existing: ApiKey, payload: ApiKeyUpdateRequest) -> dict[str, object]:
    fields = payload.model_fields_set
    if "allowed_models" not in fields and "enforced_model" not in fields:
        return {}
    allowed_models = (
        _normalize_allowed_models(payload.allowed_models)
        if "allowed_models" in fields
        else _deserialize_allowed_models(existing.allowed_models)
    )
    enforced_model = (
        _normalize_model_slug(payload.enforced_model)
        if "enforced_model" in fields
        else _normalize_model_slug(existing.enforced_model)
    )
    _validate_model_enforcement(enforced_model=enforced_model, allowed_models=allowed_models)
    changes: dict[str, object] = {}
    if "allowed_models" in fields:
        changes["allowed_models"] = _serialize_allowed_models(allowed_models)
    if "enforced_model" in fields:
        changes["enforced_model"] = enforced_model
    return changes


class ApiKeysService(ApiKeyReservationService, ApiKeyUsageService):
    def __init__(self, repository: ApiKeysRepository, usage_repository: UsageRepository | None = None) -> None:
        self._repository = repository
        self._usage_repository = usage_repository

    async def create_key(
        self,
        payload: ApiKeyCreateRequest,
        *,
        member_id: str | None = None,
    ) -> ApiKeyCreateResponse:
        now = utcnow()
        expires_at = _normalize_expires_at(payload.expires_at)
        plain_key = _generate_plain_key()
        normalized_allowed_models = _normalize_allowed_models(payload.allowed_models)
        assigned_account_ids = await self._resolve_assigned_account_ids(payload.assigned_account_ids)
        if member_id is not None and not assigned_account_ids:
            raise MemberKeyScopeRequiredError("A team member key needs at least one assigned account")
        enforced_model = _normalize_model_slug(payload.enforced_model)
        enforced_reasoning_effort = _normalize_reasoning_effort(payload.enforced_reasoning_effort)
        enforced_service_tier = _normalize_service_tier(payload.enforced_service_tier)
        traffic_class = _normalize_traffic_class(payload.traffic_class)
        _validate_model_enforcement(enforced_model=enforced_model, allowed_models=normalized_allowed_models)
        limit_rules = _resolve_limit_rules(payload)
        row = ApiKey(
            id=str(uuid.uuid4()),
            name=_normalize_name(payload.name),
            key_hash=_hash_key(plain_key),
            key_prefix=plain_key[:15],
            allowed_models=_serialize_allowed_models(normalized_allowed_models),
            apply_to_codex_model=bool(payload.apply_to_codex_model),
            enforced_model=enforced_model,
            enforced_reasoning_effort=enforced_reasoning_effort,
            enforced_service_tier=enforced_service_tier,
            account_assignment_scope_enabled=bool(assigned_account_ids),
            traffic_class=traffic_class,
            expires_at=expires_at,
            is_active=True,
            created_at=now,
            last_used_at=None,
            member_id=member_id,
        )
        try:
            created = await self._repository.create(row, commit=False)

            if assigned_account_ids:
                await self._repository.replace_account_assignments(created.id, assigned_account_ids, commit=False)

            if limit_rules:
                limit_rows = [_limit_input_to_row(li, created.id, now) for li in limit_rules]
                await self._repository.upsert_limits(created.id, limit_rows, commit=False)

            await self._repository.commit()
        except Exception:
            await self._repository.rollback()
            raise

        created = await self._repository.get_by_id(created.id)
        if created is None:
            raise ValueError("Failed to create API key")

        return _to_api_key_create_response(created, plain_key)

    async def list_keys(self) -> list[ApiKeyResponse]:
        rows = await self._repository.list_all()
        usage_summary_by_key = await self._repository.list_usage_summary_by_key()

        pooled_by_key: dict[str, PooledCreditData] = {}
        if self._usage_repository is not None:
            assigned_ids_by_key = {
                row.id: [a.account_id for a in getattr(row, "account_assignments", [])] for row in rows
            }
            needs_all_accounts = any(not assigned_ids for assigned_ids in assigned_ids_by_key.values())
            if needs_all_accounts:
                all_accounts = await self._repository.list_all_accounts()
                primary_usage = await self._usage_repository.latest_by_account("primary")
                secondary_usage = await self._usage_repository.latest_by_account("secondary")
            else:
                all_account_ids = sorted({account_id for ids in assigned_ids_by_key.values() for account_id in ids})
                all_accounts = await self._repository.list_accounts_by_ids(all_account_ids)
                primary_usage = await self._usage_repository.latest_by_account("primary", account_ids=all_account_ids)
                secondary_usage = await self._usage_repository.latest_by_account(
                    "secondary",
                    account_ids=all_account_ids,
                )
            for row in rows:
                pooled_by_key[row.id] = _compute_pooled_credits(
                    assigned_account_ids=assigned_ids_by_key[row.id],
                    all_accounts=all_accounts,
                    primary_usage=primary_usage,
                    secondary_usage=secondary_usage,
                )

        return [
            _to_api_key_response(
                row,
                usage_summary=usage_summary_by_key.get(row.id),
                pooled_credits=pooled_by_key.get(row.id),
            )
            for row in rows
        ]

    async def _resolve_update_limit_rows(
        self,
        key_id: str,
        payload: ApiKeyUpdateRequest,
    ) -> list[ApiKeyLimit] | None:
        fields = payload.model_fields_set
        limits_set = "limits" in fields or "weekly_token_limit" in fields
        reset_usage = bool(payload.reset_usage)
        if not limits_set and not reset_usage:
            return None
        now = utcnow()
        existing_limits = await self._repository.get_limits_by_key(key_id)
        if limits_set:
            return _build_limit_rows_for_update(
                key_id=key_id,
                now=now,
                submitted_limits=_resolve_limit_rules(payload),
                existing_limits=existing_limits,
                reset_usage=reset_usage,
            )
        return _build_reset_limit_rows(key_id=key_id, now=now, existing_limits=existing_limits)

    async def update_key(self, key_id: str, payload: ApiKeyUpdateRequest) -> ApiKeyResponse:
        existing = await self._repository.get_by_id(key_id)
        if existing is None:
            raise ApiKeyNotFoundError(f"API key not found: {key_id}")

        fields = payload.model_fields_set
        changes: dict[str, object] = {}
        assigned_account_ids: list[str] | None = None
        if "assigned_account_ids" in fields:
            assigned_account_ids = await self._resolve_assigned_account_ids(payload.assigned_account_ids)
            if existing.member_id is not None and not assigned_account_ids:
                raise MemberKeyScopeRequiredError("A team member key needs at least one assigned account")
            changes["account_assignment_scope_enabled"] = bool(assigned_account_ids)

        changes |= _scalar_key_changes(payload)
        changes |= _model_policy_changes(existing, payload)
        limit_rows = await self._resolve_update_limit_rows(key_id, payload)
        if "name" in fields:
            changes["name"] = _normalize_name(payload.name or "")

        try:
            row = await self._repository.update(key_id, changes, commit=False)
            if row is None:
                raise ApiKeyNotFoundError(f"API key not found: {key_id}")
            if assigned_account_ids is not None:
                await self._repository.replace_account_assignments(key_id, assigned_account_ids, commit=False)
            if limit_rows is not None:
                await self._repository.upsert_limits(key_id, limit_rows, commit=False)
            await self._repository.commit()
        except Exception:
            await self._repository.rollback()
            raise

        if fields - {"reset_usage"} or limit_rows is not None:
            row = await self._repository.get_by_id(key_id)
            if row is None:
                raise ApiKeyNotFoundError(f"API key not found: {key_id}")

        await get_api_key_cache().invalidate(row.key_hash)
        poller = get_cache_invalidation_poller()
        if poller is not None:
            await poller.bump(NAMESPACE_API_KEY)
        return _to_api_key_response(row)

    async def _resolve_assigned_account_ids(self, account_ids: list[str] | None) -> list[str]:
        normalized_account_ids = _normalize_assigned_account_ids(account_ids)
        existing_accounts = await self._repository.list_accounts_by_ids(normalized_account_ids)
        existing_account_ids = {account.id for account in existing_accounts}
        missing_account_ids = [
            account_id for account_id in normalized_account_ids if account_id not in existing_account_ids
        ]
        if missing_account_ids:
            missing = ", ".join(missing_account_ids)
            raise ApiKeyValidationError(f"Unknown account ids: {missing}")
        return normalized_account_ids

    async def delete_key(self, key_id: str) -> None:
        row = await self._repository.get_by_id(key_id)
        if row is None:
            raise ApiKeyNotFoundError(f"API key not found: {key_id}")
        deleted = await self._repository.delete(key_id)
        if not deleted:
            raise ApiKeyNotFoundError(f"API key not found: {key_id}")
        await get_api_key_cache().invalidate(row.key_hash)
        poller = get_cache_invalidation_poller()
        if poller is not None:
            await poller.bump(NAMESPACE_API_KEY)

    async def regenerate_key(self, key_id: str) -> ApiKeyCreateResponse:
        row = await self._repository.get_by_id(key_id)
        if row is None:
            raise ApiKeyNotFoundError(f"API key not found: {key_id}")
        old_key_hash = row.key_hash
        plain_key = _generate_plain_key()
        updated = await self._repository.update(
            key_id,
            {
                "key_hash": _hash_key(plain_key),
                "key_prefix": plain_key[:15],
            },
        )
        if updated is None:
            raise ApiKeyNotFoundError(f"API key not found: {key_id}")
        await get_api_key_cache().invalidate(old_key_hash)
        poller = get_cache_invalidation_poller()
        if poller is not None:
            await poller.bump(NAMESPACE_API_KEY)
        return _to_api_key_create_response(updated, plain_key)

    async def validate_key(self, plain_key: str) -> ApiKeyData:
        if not plain_key:
            raise ApiKeyInvalidError("Missing API key in Authorization header")

        key_hash = _hash_key(plain_key)
        now = utcnow()
        row = _ensure_valid_api_key_row(await self._repository.get_by_hash(key_hash))
        if row.expires_at is not None and row.expires_at < now:
            raise ApiKeyInvalidError("API key has expired")
        limits_reset = await _lazy_reset_expired_limits(self._repository, row.limits, now=now)
        refreshed = _ensure_valid_api_key_row(await self._repository.get_by_hash(key_hash)) if limits_reset else row
        if refreshed.expires_at is not None and refreshed.expires_at < now:
            raise ApiKeyInvalidError("API key has expired")
        return _to_api_key_data(refreshed)

    async def get_key_by_id(self, key_id: str) -> ApiKeyData:
        now = utcnow()
        row = _ensure_valid_api_key_row(await self._repository.get_by_id(key_id))
        if row.expires_at is not None and row.expires_at < now:
            raise ApiKeyInvalidError("API key has expired")
        return _to_api_key_data(row)

    @staticmethod
    def _now() -> datetime:
        return utcnow()
