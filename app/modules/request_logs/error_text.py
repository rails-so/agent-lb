from __future__ import annotations

from app.core.balancer.failures import PERMANENT_FAILURE_CODES

KEPT_STATUS_CODES = frozenset({401, 402, 429, 502, 503, 504, 529})
KEPT_ERROR_CODES = frozenset(PERMANENT_FAILURE_CODES) | frozenset(
    {
        "abliteration_quota_cooldown",
        "account_gone",
        "account_not_active",
        "anthropic_quota_cooldown",
        "authentication_error",
        "balance_exhausted",
        "bridge_first_event_timeout",
        "bridge_owner_unreachable",
        "bridge_socket_retired",
        "capacity_exhausted_active_sessions",
        "client_disconnected",
        "extra_usage_refused",
        "glm_quota_cooldown",
        "insufficient_quota",
        "invalid_api_key",
        "kimi_quota_cooldown",
        "mirror_token_revoked",
        "mirror_token_unavailable",
        "no_accounts",
        "no_available_abliteration_accounts",
        "no_available_anthropic_accounts",
        "no_available_glm_accounts",
        "no_available_kimi_accounts",
        "no_available_openrouter_accounts",
        "no_credit",
        "no_eligible_accounts",
        "no_gemini_account",
        "openrouter_quota_cooldown",
        "overloaded_error",
        "permission_error",
        "preferred_account_unavailable",
        "previous_response_owner_unavailable",
        "proxy_admission_timeout",
        "proxy_overloaded",
        "proxy_unavailable",
        "quota_exceeded",
        "rate_limit_error",
        "rate_limit_exceeded",
        "reauth_required",
        "response_create_gate_timeout",
        "server_is_overloaded",
        "stream_idle_timeout",
        "stream_incomplete",
        "subscription_refused",
        "upstream_circuit_open",
        "upstream_first_byte_timeout",
        "upstream_proxy_unavailable",
        "upstream_request_timeout",
        "upstream_stream_broken",
        "upstream_unavailable",
        "upstream_unreachable",
        "usage_limit_reached",
        "usage_not_included",
        "websocket_connection_limit_reached",
    }
)


def kept_error_text(text: str | None, *, error_code: str | None, status_code: int | None) -> str | None:
    code = (error_code or "").removeprefix("stream_error_")
    if code in KEPT_ERROR_CODES or status_code in KEPT_STATUS_CODES:
        return text
    if code in {f"upstream_{status}" for status in KEPT_STATUS_CODES}:
        return text
    return None
