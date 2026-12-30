from __future__ import annotations

from collections.abc import Collection

from app.core.types import JsonValue

_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "apply_patch_call"})
_ANSWER_TYPES = frozenset({f"{name}_output" for name in _CALL_TYPES})


def client_kept_answer(input_value: JsonValue, *, stored_count: int, call_ids: Collection[str] = ()) -> bool:
    if not isinstance(input_value, list):
        return False
    added = [item for item in input_value[stored_count:] if isinstance(item, dict)]
    kept = any(
        item.get("role") == "assistant" or item.get("type") == "reasoning" or item.get("type") in _CALL_TYPES
        for item in added
    )
    answered = {item.get("call_id") for item in added if item.get("type") in _ANSWER_TYPES}
    return kept and answered.issuperset(call_ids)
