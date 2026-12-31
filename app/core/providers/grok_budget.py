from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import ceil
from typing import Any

from app.core.providers.grok import canonical_grok_model
from app.core.usage.pricing import get_pricing_for_model

GROK_IMAGE_INPUT_TOKENS = 4_096
GROK_BASE_INPUT_OVERHEAD_TOKENS = 256
GROK_ITEM_OVERHEAD_TOKENS = 16
GROK_DEFAULT_OUTPUT_TOKENS = 4_096
GROK_MIN_AUTO_OUTPUT_TOKENS = 256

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
_IMAGE_BLOCK_TYPES = frozenset({"image_url", "input_image", "image"})
_FILE_BLOCK_TYPES = frozenset({"file", "input_file"})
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
    default_output_tokens: int = GROK_DEFAULT_OUTPUT_TOKENS
    min_auto_output_tokens: int = GROK_MIN_AUTO_OUTPUT_TOKENS


def _is_image_data_uri(value: object) -> bool:
    return isinstance(value, str) and value.lstrip().lower().startswith("data:image/")


def _is_image_mime(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith("image/")


def _is_image_block(node: Mapping[str, Any]) -> bool:
    block_type = node.get("type")
    if isinstance(block_type, str):
        normalized = block_type.strip().lower()
        if normalized in _IMAGE_BLOCK_TYPES:
            return True
        if normalized in _FILE_BLOCK_TYPES:
            file_obj = node.get("file")
            candidate = file_obj if isinstance(file_obj, Mapping) else node
            return (
                _is_image_data_uri(candidate.get("file_data"))
                or _is_image_data_uri(candidate.get("url"))
                or _is_image_mime(candidate.get("media_type"))
                or _is_image_mime(candidate.get("mime_type"))
            )
    return "image_url" in node


def _estimate_node_tokens(node: Any) -> int:
    if node is None:
        return 0
    if isinstance(node, str):
        if _is_image_data_uri(node):
            return GROK_IMAGE_INPUT_TOKENS
        return len(node.encode("utf-8"))
    if isinstance(node, bool):
        return 4
    if isinstance(node, (int, float)):
        return len(str(node))
    if isinstance(node, Mapping):
        if _is_image_block(node):
            return GROK_IMAGE_INPUT_TOKENS
        total = GROK_ITEM_OVERHEAD_TOKENS
        for key, value in node.items():
            total += len(str(key).encode("utf-8")) + _estimate_node_tokens(value)
        return total
    if isinstance(node, (list, tuple)):
        total = GROK_ITEM_OVERHEAD_TOKENS
        for item in node:
            total += _estimate_node_tokens(item)
        return total
    return len(str(node).encode("utf-8"))


def _grok_long_context_threshold(model: str) -> int:
    resolved = get_pricing_for_model(canonical_grok_model(model))
    if resolved is not None and resolved[1].long_context_threshold_tokens is not None:
        return int(resolved[1].long_context_threshold_tokens)
    return 200_000


def estimate_grok_input_tokens(body: Mapping[str, Any], *, model: str) -> int:
    total = GROK_BASE_INPUT_OVERHEAD_TOKENS
    for key, value in body.items():
        if key in _NON_INPUT_FIELDS:
            continue
        total += len(str(key).encode("utf-8")) + _estimate_node_tokens(value)
    previous_response_id = body.get("previous_response_id")
    if isinstance(previous_response_id, str) and previous_response_id.strip():
        total = max(total, _grok_long_context_threshold(model))
    return total


def grok_reasoning_token_reserve(body: Mapping[str, Any], *, model: str) -> int:
    effort: object = body.get("reasoning_effort")
    if effort is None:
        reasoning = body.get("reasoning")
        if isinstance(reasoning, Mapping):
            effort = reasoning.get("effort")
    if isinstance(effort, str) and effort.strip():
        return GROK_REASONING_TOKEN_RESERVES.get(effort.strip().lower(), _MAX_REASONING_TOKEN_RESERVE)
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
    return GrokRequestBudget(
        input_tokens=estimate_grok_input_tokens(body, model=model),
        reasoning_tokens=grok_reasoning_token_reserve(body, model=model),
        requested_output_tokens=requested_output,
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
    if remaining_microdollars <= 0:
        return None
    rates = _grok_effective_rates(model, input_tokens=budget.input_tokens)
    if rates is None:
        return None
    in_rate, out_rate = rates
    if budget.requested_output_tokens is not None:
        total_output = budget.requested_output_tokens + budget.reasoning_tokens
        cost = int(ceil(Decimal(budget.input_tokens) * in_rate + Decimal(total_output) * out_rate))
        if cost > remaining_microdollars:
            return None
        return budget.requested_output_tokens, cost

    floor_exact = Decimal(budget.input_tokens) * in_rate + Decimal(budget.reasoning_tokens) * out_rate
    available = Decimal(remaining_microdollars) - floor_exact
    if available <= 0 or out_rate <= 0:
        return None
    chosen = min(budget.default_output_tokens, int(available // out_rate))
    if chosen < budget.min_auto_output_tokens:
        return None
    cost = int(ceil(floor_exact + Decimal(chosen) * out_rate))
    while cost > remaining_microdollars and chosen > budget.min_auto_output_tokens:
        chosen -= 1
        cost = int(ceil(floor_exact + Decimal(chosen) * out_rate))
    if cost > remaining_microdollars:
        return None
    return chosen, cost
