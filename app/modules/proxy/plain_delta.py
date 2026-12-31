from __future__ import annotations

import json
from typing import Self

from app.core.types import JsonValue
from app.core.utils.sse import format_sse_event
from app.modules.proxy.public_payloads import text_delta_stream_key

TEXT_DELTA_TYPE = "response.output_text.delta"
_PLAIN_DELTA_TYPES = frozenset(
    {
        TEXT_DELTA_TYPE,
        "response.refusal.delta",
        "response.function_call_arguments.delta",
        "response.custom_tool_call_input.delta",
        "response.reasoning_text.delta",
        "response.reasoning_summary_text.delta",
    }
)
_ROUTED_FIELDS = frozenset({"response", "response_id", "error", "service_tier", "item"})


class PlainDelta(str):
    event_type: str
    stream_key: tuple[str | None, int | None]

    @classmethod
    def from_upstream_text(cls, text: str) -> Self | None:
        if '.delta"' not in text:
            return None
        try:
            payload: JsonValue = json.loads(text)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or not _ROUTED_FIELDS.isdisjoint(payload):
            return None
        event_type = payload.get("type")
        if not isinstance(event_type, str) or event_type not in _PLAIN_DELTA_TYPES:
            return None
        delta = cls(format_sse_event(payload))
        delta.event_type = event_type
        delta.stream_key = text_delta_stream_key(payload)
        return delta
