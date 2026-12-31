from __future__ import annotations

import logging
import sys
from hashlib import sha256
from typing import Any, TypeVar, cast

from app.core.runtime_logging import redact_log_value
from app.modules.proxy._service.support import (
    _WebSocketRequestState,
)

logger = logging.getLogger("app.modules.proxy.service")
T = TypeVar("T")


def _service_module() -> Any | None:
    return sys.modules.get("app.modules.proxy.service")


def _service_global_or(name: str, fallback: T) -> T:
    service_module = _service_module()
    if service_module is None:
        return fallback
    return cast(T, getattr(service_module, name, fallback))


def _note_oversized_response_create(
    request_state: _WebSocketRequestState,
    *,
    account_id_value: str | None,
    error_code: str,
    error_message: str | None,
) -> None:
    if _is_oversized_response_create_error(error_code, error_message):
        _note_response_create(
            request_state, account_id_value=account_id_value, error_code=error_code, reason="oversized"
        )


def _note_response_create(
    request_state: _WebSocketRequestState,
    *,
    account_id_value: str | None,
    error_code: str,
    reason: str,
) -> None:
    request_text = request_state.request_text
    if not request_text:
        return
    request_bytes = request_text.encode("utf-8", "surrogatepass")
    logger.warning(
        "Noted %s response.create request_id=%s request_log_id=%s response_id=%s account_id=%s transport=%s "
        "model=%s error_code=%s replay_count=%s bytes=%s sha256=%s",
        reason,
        request_state.request_id,
        request_state.request_log_id,
        request_state.response_id,
        account_id_value,
        request_state.transport,
        redact_log_value(request_state.model),
        error_code,
        request_state.replay_count,
        len(request_bytes),
        sha256(request_bytes).hexdigest(),
    )


def _is_oversized_response_create_error(error_code: str, error_message: str | None) -> bool:
    if error_code != "stream_incomplete" or not error_message:
        return False
    normalized = error_message.lower()
    return "1009" in normalized or "message too big" in normalized
