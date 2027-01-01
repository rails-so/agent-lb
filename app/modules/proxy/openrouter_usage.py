from __future__ import annotations

import json
from typing import TypeGuard

from app.core.anthropic.models import AnthropicErrorEvent, AnthropicUsage
from app.core.providers.grok import GROK_PROVIDER_NAME

_RESPONSES_OUTPUT_EVENTS = frozenset(
    {
        "response.output_text.delta",
        "response.output_item.added",
        "response.function_call_arguments.delta",
        "response.reasoning_summary_text.delta",
        "response.content_part.added",
    }
)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_cost_usd(usage: dict) -> float | None:
    candidates: list[float] = []
    ticks = usage.get("cost_in_usd_ticks")
    if isinstance(ticks, (int, float)) and not isinstance(ticks, bool) and ticks >= 0:
        candidates.append(float(ticks) / 10_000_000_000)
    raw_cost = usage.get("cost")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0:
        candidates.append(float(raw_cost))
    return max(candidates) if candidates else None


def _extract_usage(usage: object, *, provider_name: str | None = None) -> AnthropicUsage | None:
    if not isinstance(usage, dict):
        return None
    cost_usd = _extract_cost_usd(usage)
    if "input_tokens" in usage or "output_tokens" in usage:
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        if input_tokens is None and output_tokens is None and cost_usd is None:
            return None
        input_details = usage.get("input_tokens_details") or {}
        output_details = usage.get("output_tokens_details") or {}
        return AnthropicUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=input_details.get("cached_tokens") if isinstance(input_details, dict) else None,
            reasoning_tokens=output_details.get("reasoning_tokens") if isinstance(output_details, dict) else None,
            cost=cost_usd,
        )
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    if prompt_tokens is None and completion_tokens is None and cost_usd is None:
        return None
    total_tokens = usage.get("total_tokens")
    reasoning_tokens = completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None
    output_tokens = completion_tokens
    if (
        provider_name == GROK_PROVIDER_NAME
        and _is_int(prompt_tokens)
        and _is_int(completion_tokens)
        and _is_int(reasoning_tokens)
        and _is_int(total_tokens)
        and reasoning_tokens > 0
        and total_tokens == prompt_tokens + completion_tokens + reasoning_tokens
    ):
        output_tokens = completion_tokens + reasoning_tokens
    return AnthropicUsage(
        input_tokens=prompt_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None,
        reasoning_tokens=reasoning_tokens,
        cost=cost_usd,
    )


def chat_usage(payload: dict, *, provider_name: str | None = None) -> AnthropicUsage | None:
    direct = _extract_usage(payload.get("usage"), provider_name=provider_name)
    if direct is not None:
        return direct
    response = payload.get("response")
    if isinstance(response, dict):
        return _extract_usage(response.get("usage"), provider_name=provider_name)
    return None


def _build_stream_error(raw_error: object) -> AnthropicErrorEvent:
    if isinstance(raw_error, dict):
        raw_type = raw_error.get("type")
        if not raw_type or raw_type == "error":
            raw_type = raw_error.get("code") or raw_type
        err_type = str(raw_type) if raw_type is not None else "api_error"
        raw_message = raw_error.get("message")
        err_message = str(raw_message) if raw_message is not None else None
        return AnthropicErrorEvent(type="error", error={"type": err_type, "message": err_message})
    return AnthropicErrorEvent(type="error", error={"type": "api_error", "message": str(raw_error)})


def collect_chat_usage(
    buffer: str,
    chunk: bytes,
    usage: AnthropicUsage | None,
    *,
    provider_name: str | None = None,
):
    buffer += chunk.decode("utf-8", errors="replace")
    buffer = buffer.replace("\r\n", "\n")
    saw_output = False
    error = None
    while "\n\n" in buffer:
        block, buffer = buffer.split("\n\n", 1)
        for line in block.splitlines():
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            payload = json.loads(line[5:])
            if not isinstance(payload, dict):
                continue
            if "error" in payload and payload["error"]:
                error = _build_stream_error(payload["error"])
            elif payload.get("type") == "error":
                error = _build_stream_error(payload)
            elif payload.get("type") == "response.failed":
                resp = payload.get("response")
                raw_error = resp.get("error") if isinstance(resp, dict) else None
                error = _build_stream_error(
                    raw_error or {"type": "response_failed", "message": "Upstream response failed"}
                )
            usage = chat_usage(payload, provider_name=provider_name) or usage
            saw_output |= bool(payload.get("choices")) or payload.get("type") in _RESPONSES_OUTPUT_EVENTS
    return buffer, usage, error, saw_output
