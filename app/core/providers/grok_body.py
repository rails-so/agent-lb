from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any

_GROK_STRIPPED_HEADERS = frozenset({"anthropic-version", "anthropic-beta"})
_ALLOWED_GROK_SERVICE_TIERS = frozenset({"", "auto", "default", "standard"})
_FILE_BLOCK_TYPES = frozenset({"file", "input_file"})


class GrokResponsesBody(dict[str, Any]):
    pass


def _is_image_data_uri(value: object) -> bool:
    return isinstance(value, str) and value.lstrip().lower().startswith("data:image/")


def _contains_remote_file_reference(node: Any) -> bool:
    if isinstance(node, Mapping):
        if node.get("file_id") is not None or node.get("file_url") is not None:
            return True
        block_type = node.get("type")
        if isinstance(block_type, str) and block_type.strip().lower() in _FILE_BLOCK_TYPES:
            file_obj = node.get("file")
            candidate = file_obj if isinstance(file_obj, Mapping) else node
            url_value = candidate.get("url")
            if isinstance(url_value, str) and url_value.strip() and not _is_image_data_uri(url_value):
                return True
        return any(_contains_remote_file_reference(value) for value in node.values())
    if isinstance(node, (list, tuple)):
        return any(_contains_remote_file_reference(item) for item in node)
    return False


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
    if body.get("search_parameters") is not None:
        return "Grok models do not support search_parameters through Agent LB."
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
    if _contains_remote_file_reference(body):
        return "Grok models do not support remote file references (file_id/file_url) through Agent LB."
    return None


def sanitize_grok_body(body: dict[str, Any], headers: MutableMapping[str, str]) -> dict[str, Any]:
    for key in [name for name in headers if name.lower() in _GROK_STRIPPED_HEADERS]:
        headers.pop(key, None)
    result: dict[str, Any] = GrokResponsesBody(body) if isinstance(body, GrokResponsesBody) else dict(body)
    result.pop("cache_control", None)
    return result
