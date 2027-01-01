from __future__ import annotations

from collections.abc import Collection
from typing import Protocol

from app.core.types import JsonValue


class _OpenCalls(Protocol):
    pending_function_call_ids: list[str]
    issued_call_ids: set[str]


def note_issued_call(payload: JsonValue, request: _OpenCalls) -> None:
    if not isinstance(payload, dict) or payload.get("type") != "response.output_item.done":
        return
    item = payload.get("item")
    if not isinstance(item, dict) or not str(item.get("type")).endswith("_call"):
        return
    call_id = item.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return
    request.issued_call_ids.add(call_id)
    if item["type"] == "function_call" and call_id not in request.pending_function_call_ids:
        request.pending_function_call_ids.append(call_id)


def client_kept_answer(input_value: JsonValue, *, stored_count: int, call_ids: Collection[str] = ()) -> bool:
    if not isinstance(input_value, list):
        return False
    added = [item for item in input_value[stored_count:] if isinstance(item, dict)]
    kept = any(
        item.get("role") == "assistant" or item.get("type") == "reasoning" or str(item.get("type")).endswith("_call")
        for item in added
    )
    answered = {
        call_id
        for item in added
        if str(item.get("type")).endswith("_output") and isinstance((call_id := item.get("call_id")), str)
    }
    return kept and answered.issuperset(call_ids)
