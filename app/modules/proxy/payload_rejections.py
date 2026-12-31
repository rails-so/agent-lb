from __future__ import annotations

import logging
from collections.abc import Mapping

from pydantic import ValidationError

from app.core.errors import OpenAIErrorEnvelope
from app.core.known_words import CLIENTS, known_path, known_word, payload_shape
from app.core.openai.exceptions import ClientPayloadError
from app.core.types import JsonValue
from app.core.utils.request_id import get_request_id
from app.modules.proxy.request_policy import openai_client_payload_error, openai_validation_error

logger = logging.getLogger(__name__)

_MAX_LOGGED_ERRORS = 5


def _validation_details(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors()[:_MAX_LOGGED_ERRORS]:
        loc = ".".join(str(part) for part in error.get("loc", ()) if part != "body")
        parts.append(f"{known_path(loc)}:{error.get('type')}")
    return "; ".join(parts)


def rejected_payload_error(
    exc: ClientPayloadError | ValidationError,
    *,
    surface: str,
    payload: Mapping[str, JsonValue] | None,
    useragent: str | None = None,
) -> OpenAIErrorEnvelope:
    if isinstance(exc, ValidationError):
        error = openai_validation_error(exc)
        details = _validation_details(exc)
    else:
        error = openai_client_payload_error(exc)
        details = f"{known_path(exc.param)}:client_payload"
    logger.warning(
        "responses_payload_rejected request_id=%s surface=%s details=%s %s useragent=%s",
        get_request_id(),
        surface,
        details,
        payload_shape(payload),
        known_word((useragent or "").split("/", 1)[0], CLIENTS),
    )
    return error
