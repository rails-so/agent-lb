from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import NoReturn, TypeVar

from app.core.balancer import ResetPreferenceWindow, RoutingStrategy
from app.core.clients.proxy import ProxyResponseError
from app.core.config.settings import get_settings
from app.core.errors import (
    OpenAIErrorEnvelope,
    openai_error,
)
from app.core.metrics.prometheus import (
    PROMETHEUS_AVAILABLE,
    bridge_same_account_takeover_total,
)
from app.core.types import JsonValue
from app.db.models import DashboardSettings
from app.modules.api_keys.service_data import (
    API_KEY_USAGE_RESERVATION_DEFAULT_INPUT_TOKENS,
    API_KEY_USAGE_RESERVATION_DEFAULT_OUTPUT_TOKENS,
    API_KEY_USAGE_RESERVATION_MAX_TOKEN_BUDGET,
    ApiKeyRequestUsageBudget,
)
from app.modules.proxy._service.support import _WebSocketRequestState

logger = logging.getLogger("app.modules.proxy.service")

_TASK_CANCEL_TIMEOUT_SECONDS = 1.0
_TaskResultT = TypeVar("_TaskResultT")
_CallResultT = TypeVar("_CallResultT")
_DEFAULT_PROXY_ADMISSION_WAIT_TIMEOUT_SECONDS = 10.0

_SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE = "security_work_authorization_required"
_SECURITY_WORK_AUTHORIZATION_REQUIRED_HINTS = (
    "flagged for possible cybersecurity risk",
    "authorized for security work",
    "chatgpt.com/cyber",
)
_SECURITY_WORK_RETRY_MESSAGE = (
    "Upstream flagged this request as possible cybersecurity work. "
    "agent-lb is retrying on an account marked as authorized for security work."
)


def _proxy_admission_wait_timeout_seconds(settings: object | None = None) -> float:
    resolved_settings = settings or get_settings()
    raw_timeout = getattr(
        resolved_settings,
        "proxy_admission_wait_timeout_seconds",
        _DEFAULT_PROXY_ADMISSION_WAIT_TIMEOUT_SECONDS,
    )
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        timeout = _DEFAULT_PROXY_ADMISSION_WAIT_TIMEOUT_SECONDS
    return max(0.001, timeout)


async def _await_cancelled_task(
    task: asyncio.Task[_TaskResultT],
    *,
    timeout_seconds: float = _TASK_CANCEL_TIMEOUT_SECONDS,
    label: str,
) -> bool:
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=timeout_seconds)
    except asyncio.CancelledError:
        return True
    except TimeoutError:
        logger.warning("Timed out waiting for %s cancellation", label)
        return False
    return True


def _estimated_lease_tokens_from_request_usage_budget(budget: ApiKeyRequestUsageBudget | None) -> float:
    if budget is None:
        return 0.0
    input_tokens = _bounded_lease_token_estimate(
        budget.input_tokens,
        default=API_KEY_USAGE_RESERVATION_DEFAULT_INPUT_TOKENS,
    )
    output_tokens = _bounded_lease_token_estimate(
        budget.output_tokens,
        default=API_KEY_USAGE_RESERVATION_DEFAULT_OUTPUT_TOKENS,
    )
    return float(input_tokens + output_tokens)


def _bounded_lease_token_estimate(value: int | None, *, default: int) -> int:
    if value is None:
        return default
    return max(0, min(value, API_KEY_USAGE_RESERVATION_MAX_TOKEN_BUDGET))


def _is_local_account_cap_code(code: str | None) -> bool:
    return code in {"account_response_create_cap", "account_stream_cap"}


def _http_bridge_request_counts_against_queue(request_state: _WebSocketRequestState) -> bool:
    return not request_state.draining_until_terminal


def _http_error_status_from_payload(payload: dict[str, JsonValue] | None) -> int | None:
    if not isinstance(payload, dict):
        return None
    for status_field in ("status", "status_code"):
        status = payload.get(status_field)
        if isinstance(status, int) and not isinstance(status, bool):
            return status
    return None


def _non_empty_str(value: JsonValue, default: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def _openai_error_envelope_from_response_failed_payload(
    payload: dict[str, JsonValue] | None,
) -> OpenAIErrorEnvelope:
    default_envelope = openai_error("upstream_error", "Upstream error")
    if not isinstance(payload, dict):
        return default_envelope
    response_payload = payload.get("response")
    if not isinstance(response_payload, dict):
        return default_envelope
    error_payload = response_payload.get("error")
    if not isinstance(error_payload, dict):
        return default_envelope

    message = _non_empty_str(error_payload.get("message"), "Upstream error")
    code = _non_empty_str(error_payload.get("code"), "upstream_error")
    error_type = _non_empty_str(error_payload.get("type"), "server_error")

    envelope = openai_error(code, message, error_type)
    param_value = error_payload.get("param")
    if isinstance(param_value, str) and param_value.strip():
        envelope["error"]["param"] = param_value.strip()
    error_detail = envelope["error"]
    plan_type = error_payload.get("plan_type")
    if plan_type is not None:
        error_detail["plan_type"] = str(plan_type)
    resets_at = error_payload.get("resets_at")
    if isinstance(resets_at, int | float):
        error_detail["resets_at"] = resets_at
    resets_in = error_payload.get("resets_in_seconds")
    if isinstance(resets_in, int | float):
        error_detail["resets_in_seconds"] = resets_in
    return envelope


def _normalize_session_id(session_id: str | None) -> str | None:
    if not isinstance(session_id, str):
        return None
    stripped = session_id.strip()
    return stripped or None


def _is_missing_tool_output_error(
    *,
    code: str | None,
    param: str | None,
    message: str | None,
) -> bool:
    if code != "invalid_request_error" or param != "input" or message is None:
        return False
    normalized = " ".join(message.lower().split())
    return normalized.startswith("no tool output found for function call call_")


def _routing_strategy(settings: DashboardSettings) -> RoutingStrategy:
    value = getattr(settings, "routing_strategy", None) or "capacity_weighted"
    if value == "single_account":
        return "single_account"
    if value == "sequential_drain":
        return "sequential_drain"
    if value == "reset_drain":
        return "reset_drain"
    if value == "round_robin":
        return "round_robin"
    if value == "usage_weighted":
        return "usage_weighted"
    if value == "relative_availability":
        return "relative_availability"
    if value == "fill_first":
        return "fill_first"
    return "capacity_weighted"


async def _call_with_supported_optional_kwargs(
    func: Callable[..., Awaitable[_CallResultT]],
    /,
    *args: object,
    optional_kwargs: Mapping[str, object],
    **required_kwargs: object,
) -> _CallResultT:
    return await func(*args, **_supported_optional_kwargs(func, optional_kwargs, required_kwargs))


def _supported_optional_kwargs(
    func: Callable[..., object],
    optional_kwargs: Mapping[str, object],
    required_kwargs: Mapping[str, object],
) -> dict[str, object]:
    kwargs: dict[str, object] = dict(required_kwargs)
    kwargs.update(optional_kwargs)
    if not optional_kwargs:
        return kwargs
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return kwargs
    accepts_var_keyword = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values()
    )
    if accepts_var_keyword:
        return kwargs
    for name in optional_kwargs:
        if name not in signature.parameters:
            kwargs.pop(name, None)
    return kwargs


def _prefer_earlier_reset_window(settings: DashboardSettings) -> ResetPreferenceWindow:
    return "primary" if getattr(settings, "prefer_earlier_reset_window", None) == "primary" else "secondary"


def _remaining_budget_seconds(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _security_work_advisory_event(
    *,
    code: str,
    message: str,
    request_id: str | None,
    action: str,
    account_id: str | None = None,
) -> dict[str, JsonValue]:
    warning: dict[str, JsonValue] = {
        "code": code,
        "message": message,
        "category": "security_work_authorization",
        "action": action,
    }
    if request_id:
        warning["request_id"] = request_id
    if account_id:
        warning["account_id"] = account_id
    return {
        "type": "agent_lb.warning",
        "warning": warning,
    }


def _is_security_work_authorization_required_error(code: str | None, message: str | None) -> bool:
    normalized_code = (code or "").strip().lower()
    if normalized_code == _SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE:
        return True
    normalized_message = (message or "").strip().lower()
    if not normalized_message:
        return False
    return all(hint in normalized_message for hint in _SECURITY_WORK_AUTHORIZATION_REQUIRED_HINTS)


def _raise_proxy_unavailable(message: str) -> NoReturn:
    raise ProxyResponseError(
        502,
        openai_error("upstream_unavailable", message),
    )


def _headers_with_turn_state(headers: Mapping[str, str], turn_state: str | None) -> dict[str, str]:
    forwarded = dict(headers)
    if turn_state:
        forwarded["x-codex-turn-state"] = turn_state
    return forwarded


def _record_same_account_takeover(*, preferred_account_id: str | None, selected_account_id: str | None) -> None:
    if not PROMETHEUS_AVAILABLE or bridge_same_account_takeover_total is None or preferred_account_id is None:
        return
    if selected_account_id is None:
        bridge_same_account_takeover_total.labels(outcome="fail").inc()
    elif selected_account_id == preferred_account_id:
        bridge_same_account_takeover_total.labels(outcome="success").inc()
    else:
        bridge_same_account_takeover_total.labels(outcome="fallback").inc()


def _header_value_case_insensitive(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _headers_with_authorization(headers: Mapping[str, str], authorization: str | None) -> dict[str, str]:
    merged = dict(headers)
    if authorization is None:
        return merged
    if _header_value_case_insensitive(merged, "authorization") is not None:
        return merged
    merged["Authorization"] = authorization
    return merged


def _service_tier_from_event_payload(payload: dict[str, JsonValue] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    response = payload.get("response")
    if not isinstance(response, dict):
        return None
    return _normalize_service_tier_value(response.get("service_tier"))


def _normalize_service_tier_value(value: JsonValue) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if stripped.lower() == "fast":
        return "priority"
    return stripped
