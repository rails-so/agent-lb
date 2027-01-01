from __future__ import annotations

import asyncio
import time
from typing import (
    Mapping,
    cast,
)

import aiohttp

from app.core.clients.http import acquire_http_client
from app.core.clients.proxy_errors import (
    ProxyResponseError,
    _error_details_from_envelope,
    _error_payload_from_response,
    _service_circuit_breaker_context,
)
from app.core.clients.proxy_transport_helpers import (
    _build_upstream_headers,
    _effective_stream_timeout,
    _maybe_log_upstream_request_complete,
    _maybe_log_upstream_request_start,
    _summarize_json_payload,
)
from app.core.config.settings import get_settings
from app.core.errors import (
    openai_error,
)
from app.core.resilience.circuit_breaker import (
    CircuitBreakerOpenError,
)
from app.core.types import JsonValue


async def thread_goal_request(
    operation: str,
    payload: Mapping[str, JsonValue],
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    *,
    method: str = "POST",
    timeout_seconds: float | None = None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, JsonValue]:
    settings = get_settings()
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/codex/thread/goal/{operation}"
    upstream_headers = _build_upstream_headers(headers, access_token, account_id, accept="application/json")
    request_method = method.upper()
    total_timeout = (
        max(0.001, timeout_seconds)
        if timeout_seconds is not None
        else _effective_stream_timeout(settings.proxy_request_budget_seconds, "total")
    )
    connect_timeout = min(
        _effective_stream_timeout(settings.upstream_connect_timeout_seconds, "connect"),
        total_timeout,
    )
    timeout = aiohttp.ClientTimeout(
        total=total_timeout,
        sock_connect=connect_timeout,
        sock_read=total_timeout,
    )
    if session is None:
        lease = await acquire_http_client()
        client_session = lease.client.session
    else:
        lease = None
        client_session = session
    started_at = time.monotonic()
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    payload_dict = dict(payload)
    _maybe_log_upstream_request_start(
        kind=f"thread_goal_{operation}",
        url=url,
        headers=upstream_headers,
        method=request_method,
        payload_summary=_summarize_json_payload(payload_dict),
    )
    try:
        request_cm = (
            client_session.request(
                request_method,
                url,
                headers=upstream_headers,
                timeout=timeout,
                params={key: str(value) for key, value in payload_dict.items() if value is not None},
            )
            if request_method == "GET"
            else client_session.request(
                request_method,
                url,
                headers=upstream_headers,
                timeout=timeout,
                json=payload_dict,
            )
        )
        async with _service_circuit_breaker_context(
            request_cm,
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            if resp.status >= 400:
                try:
                    error_payload = await _error_payload_from_response(resp)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    message = str(exc) or "Request to upstream timed out"
                    error_code = "upstream_unavailable"
                    error_message = message
                    raise ProxyResponseError(
                        resp.status,
                        openai_error("upstream_unavailable", message),
                        failure_phase="status",
                    ) from exc
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(resp.status, error_payload, failure_phase="status")
            try:
                data = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                message = str(exc) or "Request to upstream timed out"
                error_code = "upstream_unavailable"
                error_message = message
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", message),
                    failure_phase="body_read",
                ) from exc
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Invalid JSON from upstream"),
                    failure_phase="parse",
                ) from exc
            if isinstance(data, dict):
                return cast(dict[str, JsonValue], data)
            error_code = "upstream_error"
            error_message = "Unexpected upstream payload"
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "Unexpected upstream payload"),
                failure_phase="parse",
            )
    except ProxyResponseError as exc:
        if error_code is None and error_message is None:
            error_code, error_message = _error_details_from_envelope(exc.payload)
        raise
    except CircuitBreakerOpenError as exc:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        raise ProxyResponseError(
            503,
            openai_error("upstream_unavailable", error_message),
            failure_phase="connect",
        ) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        message = str(exc) or "Request to upstream timed out"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    finally:
        try:
            _maybe_log_upstream_request_complete(
                kind=f"thread_goal_{operation}",
                url=url,
                headers=upstream_headers,
                method=request_method,
                started_at=started_at,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
            )
        finally:
            if lease is not None:
                await lease.close()
