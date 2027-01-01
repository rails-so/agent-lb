from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime

from app.core.auth.api_key_cache import get_api_key_cache
from app.core.cache.invalidation import NAMESPACE_API_KEY, get_cache_invalidation_poller
from app.core.exceptions import TeamMemberOverCapError, TeamMemberSuspendedError, TeamModelNotAllowedError
from app.core.utils.time import to_utc_naive, utcnow
from app.db.access_models import TeamMember, TeamMemberStatus
from app.db.request_models import ApiKey
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.schemas import (
    V1UsageMemberResponse,
    V1UsageMemberWindowResponse,
    V1UsagePoolWindowResponse,
)
from app.modules.team import provider_pool_share
from app.modules.team.member_policy import (
    compute_gate,
    cost_cap_for,
    deserialize_allowed_models,
    model_is_allowed,
    serialize_allowed_models,
    status_value,
    token_cap_for,
)
from app.modules.team.pool_share import reset_pool_share_cache
from app.modules.team.repository import TeamRepository
from app.modules.team.schemas import (
    TeamMemberCreateRequest,
    TeamMemberKeyResponse,
    TeamMemberResponse,
    TeamMemberUpdateRequest,
    TeamMemberUsageResponse,
    TeamPoolWindowResponse,
    TeamUsageResponse,
    TeamUsageWindowResponse,
)
from app.modules.team.windows import TEAM_WINDOWS, window_end, window_start

logger = logging.getLogger(__name__)

_AGGREGATE_CACHE_TTL_SECONDS = 5.0

MEMBER_CONTACT_LINE = "Text Alex if you have any questions."

_SPECIAL_MEMBER_UPDATE_FIELDS = frozenset(
    {
        "name",
        "email",
        "status",
        "allowed_models",
        "notes",
        "pool_share_percent_by_provider",
        "pool_share_account_ids",
    }
)


class TeamMemberNotFoundError(ValueError):
    pass


class TeamValidationError(ValueError):
    pass


def _monotonic() -> float:
    return time.monotonic()


_aggregate_cache: dict[tuple[str, str], tuple[float, datetime, TeamUsageWindowResponse]] = {}


def reset_team_usage_cache() -> None:
    _aggregate_cache.clear()


def invalidate_team_member_caches() -> None:
    reset_team_usage_cache()
    reset_pool_share_cache()
    get_api_key_cache().clear()


async def bump_api_key_cache_namespace() -> None:
    poller = get_cache_invalidation_poller()
    if poller is not None:
        await poller.bump(NAMESPACE_API_KEY)


class TeamService:
    def __init__(self, repository: TeamRepository) -> None:
        self._repository = repository

    async def check_member_gate(self, api_key: ApiKeyData, model: str | None, *, provider: str | None = None) -> None:
        try:
            await self._check_member_gate(api_key, model, provider=provider)
        except (TeamMemberSuspendedError, TeamModelNotAllowedError, TeamMemberOverCapError) as exc:
            logger.warning(
                "team_gate_refused key_id=%s model=%r code=%s message=%r",
                getattr(api_key, "id", None),
                model,
                exc.code,
                exc.message,
            )
            raise

    async def _check_member_gate(self, api_key: ApiKeyData, model: str | None, *, provider: str | None = None) -> None:
        member_id = getattr(api_key, "member_id", None)
        if not member_id:
            return

        member = await self._repository.get_by_id(member_id)
        if member is None:
            return

        if status_value(member.status) == TeamMemberStatus.SUSPENDED.value:
            raise TeamMemberSuspendedError(f"Your Agent LB access is switched off for now. {MEMBER_CONTACT_LINE}")

        allowed_models = deserialize_allowed_models(member.allowed_models)
        if allowed_models and model is not None and not model_is_allowed(model, allowed_models):
            raise TeamModelNotAllowedError(
                f"The model '{model}' isn't turned on for you. Pick another model and try again. {MEMBER_CONTACT_LINE}"
            )

        now = utcnow()
        for window in TEAM_WINDOWS:
            cost_cap = cost_cap_for(member, window)
            token_cap = token_cap_for(member, window)
            if cost_cap is None and token_cap is None:
                continue

            totals = await self._usage_for_window(member.id, window, now=now)
            if cost_cap is not None and totals.cost_usd >= float(cost_cap):
                raise _over_cap_error(window, now, f"cost cap ${float(cost_cap):.2f}")
            if token_cap is not None and totals.tokens >= int(token_cap):
                raise _over_cap_error(window, now, f"token cap {int(token_cap)}")

        await provider_pool_share.enforce_pool_share_gate(
            self._repository._session,
            member,
            now=now,
            model=model,
            provider=provider,
            contact_line=MEMBER_CONTACT_LINE,
        )

    async def _usage_for_window(self, member_id: str, window: str, *, now: datetime) -> TeamUsageWindowResponse:
        cache_key = (member_id, window)
        cached = _aggregate_cache.get(cache_key)
        clock = _monotonic()
        since = window_start(window, now)
        if cached is not None and clock < cached[0] and cached[1] == since:
            return cached[2]

        totals = await self._repository.aggregate_usage(member_id, since=since)
        _aggregate_cache[cache_key] = (clock + _AGGREGATE_CACHE_TTL_SECONDS, since, totals)
        return totals

    async def list_members(self) -> list[TeamMemberResponse]:
        members = await self._repository.list_all()
        if not members:
            return []
        keys_by_member = await self._repository.list_keys_by_members([member.id for member in members])
        now = utcnow()
        results: list[TeamMemberResponse] = []
        for member in members:
            usage = {
                window: await self._repository.aggregate_usage(member.id, since=window_start(window, now))
                for window in TEAM_WINDOWS
            }
            pool_windows = await provider_pool_share.member_pool_share_windows(
                self._repository._session, member, now=now
            )
            results.append(
                _to_member_response(
                    member,
                    usage=usage,
                    keys=keys_by_member.get(member.id, []),
                    pool_windows=pool_windows,
                ),
            )
        return results

    async def get_member(self, member_id: str) -> TeamMemberResponse:
        member = await self._require_member(member_id)
        now = utcnow()
        usage = {
            window: await self._repository.aggregate_usage(member.id, since=window_start(window, now))
            for window in TEAM_WINDOWS
        }
        keys = await self._repository.list_keys_by_member(member.id)
        pool_windows = await provider_pool_share.member_pool_share_windows(self._repository._session, member, now=now)
        return _to_member_response(member, usage=usage, keys=keys, pool_windows=pool_windows)

    async def create_member(self, payload: TeamMemberCreateRequest) -> TeamMemberResponse:
        name = _normalize_name(payload.name)
        if await self._repository.get_by_name(name) is not None:
            raise TeamValidationError(f"Team member already exists: {name}")
        now = utcnow()
        row = TeamMember(
            id=str(uuid.uuid4()),
            name=name,
            email=_normalize_optional_text(payload.email),
            status=TeamMemberStatus(_normalize_status(payload.status)),
            cost_cap_day_usd=payload.cost_cap_day_usd,
            cost_cap_week_usd=payload.cost_cap_week_usd,
            cost_cap_month_usd=payload.cost_cap_month_usd,
            token_cap_day=payload.token_cap_day,
            token_cap_week=payload.token_cap_week,
            token_cap_month=payload.token_cap_month,
            allowed_models=serialize_allowed_models(payload.allowed_models),
            notes=_normalize_optional_text(payload.notes),
            pool_share_percent=payload.pool_share_percent,
            pool_share_percent_by_provider=provider_pool_share.normalize_pool_share_percent_by_provider(
                payload.pool_share_percent_by_provider
            ),
            created_at=now,
            updated_at=now,
        )
        created = await self._repository.create(row)
        invalidate_team_member_caches()
        await bump_api_key_cache_namespace()
        pool_windows = await provider_pool_share.member_pool_share_windows(self._repository._session, created, now=now)
        return _to_member_response(created, usage=_empty_usage(), keys=[], pool_windows=pool_windows)

    async def update_member(self, member_id: str, payload: TeamMemberUpdateRequest) -> TeamMemberResponse:
        member = await self._require_member(member_id)
        changes: dict[str, object] = payload.model_dump(
            exclude_unset=True,
            exclude=_SPECIAL_MEMBER_UPDATE_FIELDS,
        )
        if "name" in payload.model_fields_set and payload.name is not None:
            name = _normalize_name(payload.name)
            existing = await self._repository.get_by_name(name)
            if existing is not None and existing.id != member.id:
                raise TeamValidationError(f"Team member already exists: {name}")
            changes["name"] = name
        changes |= _special_member_changes(member, payload)
        self._repository.apply_changes(member, changes)
        member.updated_at = utcnow()

        await self._repository.commit()
        invalidate_team_member_caches()
        await bump_api_key_cache_namespace()
        return await self.get_member(member.id)

    async def delete_member(self, member_id: str) -> None:
        await self._require_member(member_id)
        deleted = await self._repository.delete(member_id)
        if not deleted:
            raise TeamMemberNotFoundError(f"Team member not found: {member_id}")
        invalidate_team_member_caches()
        await bump_api_key_cache_namespace()

    async def get_member_usage(self, member_id: str, window: str) -> TeamMemberUsageResponse:
        member = await self._require_member(member_id)
        if window not in TEAM_WINDOWS:
            raise TeamValidationError(f"Unknown window: {window}")
        now = utcnow()
        since = window_start(window, now)
        return TeamMemberUsageResponse(
            member_id=member.id,
            window=window,
            window_start=since,
            window_end=window_end(window, now),
            totals=await self._repository.aggregate_usage(member.id, since=since),
            models=await self._repository.aggregate_usage_by_model(member.id, since=since),
            series=await self._repository.aggregate_usage_by_day(member.id, since=since),
        )

    async def get_member_self_status(self, member_id: str) -> V1UsageMemberResponse | None:
        member = await self._repository.get_by_id(member_id)
        if member is None:
            return None

        now = utcnow()
        usage = {window: await self._usage_for_window(member.id, window, now=now) for window in TEAM_WINDOWS}
        pool_windows = await provider_pool_share.member_pool_share_windows(self._repository._session, member, now=now)
        return V1UsageMemberResponse(
            id=member.id,
            name=member.name,
            status=status_value(member.status),
            gate=compute_gate(member, usage, pool_windows),
            allowed_models=deserialize_allowed_models(member.allowed_models),
            pool_share_percent=None if member.pool_share_percent is None else float(member.pool_share_percent),
            pool_share_percent_by_provider=provider_pool_share.member_pool_share_percent_by_provider(member),
            pool_windows=[
                V1UsagePoolWindowResponse(
                    window=pool_window.window,
                    used_percent=pool_window.used_percent,
                    limit_percent=pool_window.limit_percent,
                    reset_at=pool_window.reset_at.isoformat() + "Z",
                    provider=pool_window.provider,
                )
                for pool_window in pool_windows
            ],
            windows=[
                V1UsageMemberWindowResponse(
                    window=window,
                    cost_cap_usd=_optional_float(cost_cap_for(member, window)),
                    token_cap=_optional_int(token_cap_for(member, window)),
                    cost_usd=usage[window].cost_usd,
                    tokens=usage[window].tokens,
                    window_start=window_start(window, now).isoformat() + "Z",
                    window_end=window_end(window, now).isoformat() + "Z",
                )
                for window in TEAM_WINDOWS
            ],
        )

    async def _require_member(self, member_id: str) -> TeamMember:
        member = await self._repository.get_by_id(member_id)
        if member is None:
            raise TeamMemberNotFoundError(f"Team member not found: {member_id}")
        return member


def _special_member_changes(member: TeamMember, payload: TeamMemberUpdateRequest) -> dict[str, object]:
    fields = payload.model_fields_set
    changes: dict[str, object] = {}
    if "email" in fields:
        changes["email"] = _normalize_optional_text(payload.email)
    if "status" in fields and payload.status is not None:
        changes["status"] = TeamMemberStatus(_normalize_status(payload.status))
    if "allowed_models" in fields:
        changes["allowed_models"] = serialize_allowed_models(payload.allowed_models)
    if "notes" in fields:
        changes["notes"] = _normalize_optional_text(payload.notes)
    if "pool_share_percent_by_provider" in fields:
        changes["pool_share_percent_by_provider"] = provider_pool_share.merge_pool_share_percent_by_provider(
            member,
            payload.pool_share_percent_by_provider,
        )
    if "pool_share_account_ids" in fields:
        changes["pool_share_account_ids"] = sorted(set(payload.pool_share_account_ids or [])) or None
    return changes


def _normalize_status(status: str | None) -> str:
    value = (status or TeamMemberStatus.ACTIVE.value).strip().lower()
    if value not in {member.value for member in TeamMemberStatus}:
        raise TeamValidationError(f"Unknown team member status: {status}")
    return value


def _normalize_name(name: str) -> str:
    normalized = (name or "").strip()
    if not normalized:
        raise TeamValidationError("Team member name must not be blank")
    return normalized


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _empty_usage() -> dict[str, TeamUsageWindowResponse]:
    return {window: TeamUsageWindowResponse(cost_usd=0.0, tokens=0) for window in TEAM_WINDOWS}


def _over_cap_error(window: str, now: datetime, detail: str) -> TeamMemberOverCapError:
    reset_at = window_end(window, now)
    return TeamMemberOverCapError(
        f"You've used your {window} allowance ({detail}); it resets at {_reset_text(reset_at)}. {MEMBER_CONTACT_LINE}",
        window=window,
        reset_at=reset_at,
    )


def _reset_text(reset_at: datetime) -> str:
    return reset_at.strftime("%a %H:%M UTC")


def _to_member_response(
    member: TeamMember,
    *,
    usage: dict[str, TeamUsageWindowResponse],
    keys: list[ApiKey],
    pool_windows: list[TeamPoolWindowResponse] | None = None,
) -> TeamMemberResponse:
    empty = TeamUsageWindowResponse(cost_usd=0.0, tokens=0)
    return TeamMemberResponse(
        id=member.id,
        name=member.name,
        email=member.email,
        status=status_value(member.status),
        cost_cap_day_usd=_optional_float(member.cost_cap_day_usd),
        cost_cap_week_usd=_optional_float(member.cost_cap_week_usd),
        cost_cap_month_usd=_optional_float(member.cost_cap_month_usd),
        token_cap_day=_optional_int(member.token_cap_day),
        token_cap_week=_optional_int(member.token_cap_week),
        token_cap_month=_optional_int(member.token_cap_month),
        allowed_models=deserialize_allowed_models(member.allowed_models),
        notes=member.notes,
        created_at=to_utc_naive(member.created_at),
        updated_at=to_utc_naive(member.updated_at),
        usage=TeamUsageResponse(
            day=usage.get("day", empty),
            week=usage.get("week", empty),
            month=usage.get("month", empty),
        ),
        gate=compute_gate(member, usage, pool_windows),
        pool_share_percent=_optional_float(member.pool_share_percent),
        pool_share_percent_by_provider=provider_pool_share.member_pool_share_percent_by_provider(member),
        pool_share=pool_windows or [],
        pool_share_known=bool(pool_windows),
        pool_share_account_ids=member.pool_share_account_ids,
        keys=[
            TeamMemberKeyResponse(
                id=key.id,
                name=key.name,
                key_prefix=key.key_prefix,
                is_active=key.is_active,
                last_used_at=key.last_used_at,
            )
            for key in keys
        ],
    )


def _optional_float(value: float | None) -> float | None:
    return None if value is None else float(value)


def _optional_int(value: int | None) -> int | None:
    return None if value is None else int(value)
