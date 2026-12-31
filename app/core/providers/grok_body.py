from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any

_GROK_STRIPPED_HEADERS = frozenset({"anthropic-version", "anthropic-beta"})
_ALLOWED_GROK_SERVICE_TIERS = frozenset({"", "auto", "default", "standard"})


class GrokResponsesBody(dict[str, Any]):
    pass


def validate_grok_request_body(body: Mapping[str, Any]) -> str | None:
    n_value = body.get("n")
    if isinstance(n_value, int) and not isinstance(n_value, bool) and n_value > 1:
        return "Grok models do not support n > 1."
    service_tier = body.get("service_tier")
    if service_tier is not None:
        if not isinstance(service_tier, str) or service_tier.strip().lower() not in _ALLOWED_GROK_SERVICE_TIERS:
            return "Grok models do not support custom service_tier values through Agent LB."
    for field in ("max_output_tokens", "max_tokens", "max_completion_tokens"):
        limit_value = body.get(field)
        if limit_value is not None and (
            isinstance(limit_value, bool) or not isinstance(limit_value, int) or limit_value <= 0
        ):
            return f"{field} must be a positive integer."
    return None


def sanitize_grok_body(body: dict[str, Any], headers: MutableMapping[str, str]) -> dict[str, Any]:
    for key in [name for name in headers if name.lower() in _GROK_STRIPPED_HEADERS]:
        headers.pop(key, None)
    result: dict[str, Any] = GrokResponsesBody(body) if isinstance(body, GrokResponsesBody) else dict(body)
    result.pop("cache_control", None)
    return result
