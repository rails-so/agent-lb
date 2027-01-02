from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any

_GROK_STRIPPED_HEADERS = frozenset({"anthropic-version", "anthropic-beta"})
_ALLOWED_GROK_SERVICE_TIERS = frozenset({"", "auto", "default", "standard"})
_FILE_BLOCK_TYPES = frozenset({"file", "input_file"})
_ALLOWED_GROK_TOP_LEVEL_FIELDS = frozenset(
    {
        "model",
        "messages",
        "input",
        "instructions",
        "stream",
        "stream_options",
        "max_output_tokens",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "presence_penalty",
        "frequency_penalty",
        "seed",
        "stop",
        "service_tier",
        "store",
        "user",
        "n",
        "reasoning",
        "reasoning_effort",
        "previous_response_id",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "response_format",
        "text",
        "truncation",
        "metadata",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "cache_control",
    }
)


class GrokResponsesBody(dict[str, Any]):
    pass


def _contains_file_input(node: Any) -> bool:
    if isinstance(node, Mapping):
        if node.get("file_id") is not None or node.get("file_url") is not None:
            return True
        block_type = node.get("type")
        if isinstance(block_type, str) and block_type.strip().lower() in _FILE_BLOCK_TYPES:
            return True
        return any(_contains_file_input(value) for value in node.values())
    if isinstance(node, (list, tuple)):
        return any(_contains_file_input(item) for item in node)
    return False


def validate_grok_request_body(body: Mapping[str, Any]) -> str | None:
    for key in body:
        if key not in _ALLOWED_GROK_TOP_LEVEL_FIELDS:
            return f"Grok models do not support '{key}' through Agent LB."
    n_value = body.get("n")
    if n_value is not None and (isinstance(n_value, bool) or not isinstance(n_value, int) or n_value != 1):
        return "Grok models only support n = 1."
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
    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            return "tools must be a list."
        for tool in tools:
            if not isinstance(tool, Mapping):
                return "Grok models only support function tools through Agent LB."
            tool_type = tool.get("type")
            if not isinstance(tool_type, str) or tool_type.strip().lower() != "function":
                return "Grok models only support function tools through Agent LB."
    tool_choice = body.get("tool_choice")
    if isinstance(tool_choice, Mapping):
        choice_type = tool_choice.get("type")
        if not isinstance(choice_type, str) or choice_type.strip().lower() != "function":
            return "Grok models only support function tool_choice values through Agent LB."
    if _contains_file_input(body.get("messages")) or _contains_file_input(body.get("input")):
        return "Grok models do not support file or input_file attachments through Agent LB."
    return None


def sanitize_grok_body(body: dict[str, Any], headers: MutableMapping[str, str]) -> dict[str, Any]:
    for key in [name for name in headers if name.lower() in _GROK_STRIPPED_HEADERS]:
        headers.pop(key, None)
    result: dict[str, Any] = GrokResponsesBody(body) if isinstance(body, GrokResponsesBody) else dict(body)
    result.pop("cache_control", None)
    return result
