from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import ceil
from typing import Any

from app.core.providers.grok import GROK_MODEL_SPECS, canonical_grok_model
from app.core.usage.pricing import get_pricing_for_model

GROK_IMAGE_INPUT_TOKENS = 4_096
GROK_BASE_INPUT_OVERHEAD_TOKENS = 256
GROK_ITEM_OVERHEAD_TOKENS = 16
GROK_DEFAULT_OUTPUT_TOKENS = 4_096
GROK_MIN_AUTO_OUTPUT_TOKENS = 256
GROK_MIN_RESERVATION_MICRODOLLARS = 50_000

GROK_DEFAULT_REASONING_EFFORT: dict[str, str] = {
    "grok-4.7": "high",
    "grok-5-beta": "medium",
}

GROK_REASONING_TOKEN_RESERVES: dict[str, int] = {
    "low": 8_192,
    "medium": 16_384,
    "high": 32_768,
    "xhigh": 65_536,
    "max": 65_536,
}

_MAX_REASONING_TOKEN_RESERVE = max(GROK_REASONING_TOKEN_RESERVES.values())
_IMAGE_BLOCK_TYPES = frozenset({"image_url", "input_image"})
_CONTENT_FIELDS = frozenset({"messages", "input"})
_MAX_REMOTE_IMAGE_URL_BYTES = 4_096
_NON_INPUT_FIELDS = frozenset(
    {
        "model",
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
        "service_tier",
        "store",
        "user",
        "n",
        "reasoning",
        "reasoning_effort",
        "previous_response_id",
    }
)


@dataclass(frozen=True, slots=True)
class GrokRequestBudget:
    input_tokens: int
    reasoning_tokens: int
    requested_output_tokens: int | None
    tool_output_tokens: int = 0
    default_output_tokens: int = GROK_DEFAULT_OUTPUT_TOKENS
    min_auto_output_tokens: int = GROK_MIN_AUTO_OUTPUT_TOKENS


def _is_verified_image_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.lstrip()
    lowered = stripped.lower()
    if lowered.startswith("data:image/"):
        return True
    if lowered.startswith(("https://", "http://")):
        return len(stripped.encode("utf-8")) <= _MAX_REMOTE_IMAGE_URL_BYTES
    return False


def _is_image_block(node: Mapping[str, Any]) -> bool:
    block_type = node.get("type")
    if not isinstance(block_type, str) or block_type.strip().lower() not in _IMAGE_BLOCK_TYPES:
        return False
    image_url = node.get("image_url")
    if isinstance(image_url, str) and _is_verified_image_url(image_url):
        return True
    if isinstance(image_url, Mapping) and _is_verified_image_url(image_url.get("url")):
        return True
    return _is_verified_image_url(node.get("url"))


def _estimate_image_block_tokens(node: Mapping[str, Any]) -> int:
    total = GROK_IMAGE_INPUT_TOKENS
    for key, value in node.items():
        if key in {"type", "detail"}:
            continue
        if key == "image_url":
            if isinstance(value, str) and _is_verified_image_url(value):
                continue
            if isinstance(value, Mapping) and _is_verified_image_url(value.get("url")):
                for sub_key, sub_val in value.items():
                    if sub_key in {"url", "detail"}:
                        continue
                    total += len(str(sub_key).encode("utf-8")) + _estimate_node_tokens(sub_val, in_content=False)
                continue
        if key == "url" and _is_verified_image_url(value):
            continue
        total += len(str(key).encode("utf-8")) + _estimate_node_tokens(value, in_content=False)
    return total


def _estimate_node_tokens(node: Any, *, in_content: bool = False) -> int:
    if node is None:
        return 0
    if isinstance(node, str):
        return len(node.encode("utf-8"))
    if isinstance(node, bool):
        return 4
    if isinstance(node, (int, float)):
        return len(str(node))
    if isinstance(node, Mapping):
        if in_content and _is_image_block(node):
            return _estimate_image_block_tokens(node)
        total = GROK_ITEM_OVERHEAD_TOKENS
        for key, value in node.items():
            total += len(str(key).encode("utf-8")) + _estimate_node_tokens(value, in_content=in_content)
        return total
    if isinstance(node, (list, tuple)):
        total = GROK_ITEM_OVERHEAD_TOKENS
        for item in node:
            total += _estimate_node_tokens(item, in_content=in_content)
        return total
    return len(str(node).encode("utf-8"))


def _grok_max_context_tokens(model: str) -> int:
    spec = GROK_MODEL_SPECS.get(canonical_grok_model(model))
    if spec is not None and spec.context_length > 0:
        return int(spec.context_length)
    return 576_000


def _grok_max_output_tokens(model: str) -> int:
    spec = GROK_MODEL_SPECS.get(canonical_grok_model(model))
    if spec is not None and spec.max_output_tokens > 0:
        return int(spec.max_output_tokens)
    return 128_000


def estimate_grok_input_tokens(body: Mapping[str, Any], *, model: str) -> int:
    total = GROK_BASE_INPUT_OVERHEAD_TOKENS
    for key, value in body.items():
        if key in _NON_INPUT_FIELDS:
            continue
        total += len(str(key).encode("utf-8")) + _estimate_node_tokens(value, in_content=key in _CONTENT_FIELDS)
    previous_response_id = body.get("previous_response_id")
    if isinstance(previous_response_id, str) and previous_response_id.strip():
        total = max(total, _grok_max_context_tokens(model))
    return total


def _effort_reserve(effort: object) -> int | None:
    if effort is None:
        return None
    if isinstance(effort, str):
        normalized = effort.strip().lower()
        if not normalized:
            return None
        return GROK_REASONING_TOKEN_RESERVES.get(normalized, _MAX_REASONING_TOKEN_RESERVE)
    return _MAX_REASONING_TOKEN_RESERVE


def grok_reasoning_token_reserve(body: Mapping[str, Any], *, model: str) -> int:
    candidates: list[int] = []
    top_reserve = _effort_reserve(body.get("reasoning_effort"))
    if top_reserve is not None:
        candidates.append(top_reserve)
    reasoning = body.get("reasoning")
    if isinstance(reasoning, Mapping):
        nested_reserve = _effort_reserve(reasoning.get("effort"))
        if nested_reserve is not None:
            candidates.append(nested_reserve)
    if candidates:
        return max(candidates)
    default_effort = GROK_DEFAULT_REASONING_EFFORT.get(canonical_grok_model(model), "high")
    return GROK_REASONING_TOKEN_RESERVES[default_effort]


def build_grok_request_budget(
    model: str,
    body: Mapping[str, Any],
    *,
    output_limit_fields: tuple[str, ...],
) -> GrokRequestBudget:
    explicit_limits = [
        value
        for field in output_limit_fields
        if isinstance((value := body.get(field)), int) and not isinstance(value, bool) and value > 0
    ]
    requested_output = max(explicit_limits) if explicit_limits else None
    has_tools = isinstance(body.get("tools"), list) and len(body["tools"]) > 0
    return GrokRequestBudget(
        input_tokens=estimate_grok_input_tokens(body, model=model),
        reasoning_tokens=grok_reasoning_token_reserve(body, model=model),
        requested_output_tokens=requested_output,
        tool_output_tokens=_grok_max_output_tokens(model) if has_tools else 0,
    )


def _grok_effective_rates(model: str, *, input_tokens: int) -> tuple[Decimal, Decimal] | None:
    resolved = get_pricing_for_model(canonical_grok_model(model))
    if resolved is None:
        return None
    _, price = resolved
    is_long_context = (
        price.long_context_threshold_tokens is not None
        and (
            input_tokens >= price.long_context_threshold_tokens
            if price.long_context_inclusive
            else input_tokens > price.long_context_threshold_tokens
        )
        and price.long_context_input_per_1m is not None
        and price.long_context_output_per_1m is not None
    )
    if is_long_context:
        assert price.long_context_input_per_1m is not None
        assert price.long_context_output_per_1m is not None
        return Decimal(str(price.long_context_input_per_1m)), Decimal(str(price.long_context_output_per_1m))
    return Decimal(str(price.input_per_1m)), Decimal(str(price.output_per_1m))


def grok_worst_case_cost_microdollars(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
) -> int | None:
    rates = _grok_effective_rates(model, input_tokens=input_tokens)
    if rates is None:
        return None
    in_rate, out_rate = rates
    exact = Decimal(max(0, input_tokens)) * in_rate + Decimal(max(0, output_tokens)) * out_rate
    return int(ceil(exact))


def size_grok_output_tokens_for_remaining(
    model: str,
    *,
    budget: GrokRequestBudget,
    remaining_microdollars: int,
) -> tuple[int, int] | None:
    if remaining_microdollars < GROK_MIN_RESERVATION_MICRODOLLARS:
        return None
    rates = _grok_effective_rates(model, input_tokens=budget.input_tokens)
    if rates is None:
        return None
    in_rate, out_rate = rates
    if budget.requested_output_tokens is not None:
        effective_output = max(budget.requested_output_tokens, budget.tool_output_tokens)
        total_output = effective_output + budget.reasoning_tokens
        cost = max(
            GROK_MIN_RESERVATION_MICRODOLLARS,
            int(ceil(Decimal(budget.input_tokens) * in_rate + Decimal(total_output) * out_rate)),
        )
        if cost > remaining_microdollars:
            return None
        return budget.requested_output_tokens, cost

    floor_output = budget.reasoning_tokens + budget.tool_output_tokens
    floor_exact = Decimal(budget.input_tokens) * in_rate + Decimal(floor_output) * out_rate
    available = Decimal(remaining_microdollars) - floor_exact
    if available <= 0 or out_rate <= 0:
        return None
    if budget.tool_output_tokens > 0:
        chosen = min(budget.default_output_tokens, budget.tool_output_tokens)
        cost = max(
            GROK_MIN_RESERVATION_MICRODOLLARS,
            int(ceil(Decimal(budget.input_tokens) * in_rate + Decimal(floor_output) * out_rate)),
        )
        if cost > remaining_microdollars:
            return None
        return chosen, cost
    chosen = min(budget.default_output_tokens, int(available // out_rate))
    if chosen < budget.min_auto_output_tokens:
        return None
    cost = max(GROK_MIN_RESERVATION_MICRODOLLARS, int(ceil(floor_exact + Decimal(chosen) * out_rate)))
    while cost > remaining_microdollars and chosen > budget.min_auto_output_tokens:
        chosen -= 1
        cost = max(GROK_MIN_RESERVATION_MICRODOLLARS, int(ceil(floor_exact + Decimal(chosen) * out_rate)))
    if cost > remaining_microdollars:
        return None
    return chosen, cost
