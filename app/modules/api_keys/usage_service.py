from __future__ import annotations

from datetime import datetime, timedelta

from app.modules.api_keys.key_validation import _lazy_reset_expired_limits
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.schemas import ApiKeyTrendsResponse, ApiKeyUsage7DayResponse
from app.modules.api_keys.service_data import (
    _DETAIL_BUCKET_SECONDS,
    _SPARKLINE_DAYS,
    ApiKeySelfUsageData,
)
from app.modules.api_keys.usage_calculations import _build_api_key_trends
from app.modules.proxy.schemas import V1UsageLimitResponse


class ApiKeyUsageService:
    _repository: ApiKeysRepository

    @staticmethod
    def _now() -> datetime:
        raise NotImplementedError

    async def get_key_trends(self, key_id: str) -> ApiKeyTrendsResponse | None:
        row = await self._repository.get_by_id(key_id)
        if row is None:
            return None
        now = self._now()
        since = now - timedelta(days=_SPARKLINE_DAYS)
        buckets = await self._repository.trends_by_key(
            key_id,
            since,
            now,
            _DETAIL_BUCKET_SECONDS,
        )
        return _build_api_key_trends(key_id, buckets, since, now, _DETAIL_BUCKET_SECONDS)

    async def get_key_usage_summary_for_self(self, key_id: str) -> ApiKeySelfUsageData | None:
        row = await self._repository.get_by_id(key_id)
        if row is None:
            return None

        now = self._now()

        limits_reset = await _lazy_reset_expired_limits(self._repository, row.limits, now=now)
        refreshed = await self._repository.get_by_id(key_id) if limits_reset else row
        if refreshed is None:
            return None

        usage = await self._repository.get_usage_summary_by_key_id(key_id)
        limits = [
            V1UsageLimitResponse(
                limit_type=limit.limit_type.value,
                limit_window=limit.limit_window.value,
                max_value=limit.max_value,
                current_value=(current_value := max(0, min(limit.current_value, limit.max_value))),
                remaining_value=max(0, limit.max_value - current_value),
                model_filter=limit.model_filter,
                reset_at=limit.reset_at.isoformat() + "Z",
                source="api_key_limit",
            )
            for limit in refreshed.limits
        ]
        return ApiKeySelfUsageData(
            request_count=usage.request_count,
            total_tokens=usage.total_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            total_cost_usd=usage.total_cost_usd,
            limits=limits,
        )

    async def get_key_usage_7d(self, key_id: str) -> ApiKeyUsage7DayResponse | None:
        row = await self._repository.get_by_id(key_id)
        if row is None:
            return None
        now = self._now()
        since = now - timedelta(days=7)
        return await self._repository.usage_7d(key_id, since, now)
