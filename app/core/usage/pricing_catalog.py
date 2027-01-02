from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPrice:
    input_per_1m: float
    output_per_1m: float
    cached_input_per_1m: float | None = None
    priority_multiplier: float | None = None
    priority_input_per_1m: float | None = None
    priority_output_per_1m: float | None = None
    priority_cached_input_per_1m: float | None = None
    flex_input_per_1m: float | None = None
    flex_output_per_1m: float | None = None
    flex_cached_input_per_1m: float | None = None
    long_context_threshold_tokens: float | None = None
    long_context_inclusive: bool = False
    long_context_input_per_1m: float | None = None
    long_context_output_per_1m: float | None = None
    long_context_cached_input_per_1m: float | None = None


DEFAULT_PRICING_MODELS: dict[str, ModelPrice] = {
    "gpt-6.3-astra": ModelPrice(
        input_per_1m=8.0,
        cached_input_per_1m=0.40,
        output_per_1m=40.0,
        priority_input_per_1m=16.0,
        priority_cached_input_per_1m=0.80,
        priority_output_per_1m=80.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=16.0,
        long_context_cached_input_per_1m=0.80,
        long_context_output_per_1m=60.0,
    ),
    "gpt-6.2-astra": ModelPrice(
        input_per_1m=8.0,
        cached_input_per_1m=0.40,
        output_per_1m=40.0,
        priority_input_per_1m=16.0,
        priority_cached_input_per_1m=0.80,
        priority_output_per_1m=80.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=16.0,
        long_context_cached_input_per_1m=0.80,
        long_context_output_per_1m=60.0,
    ),
    "gpt-6-astra": ModelPrice(
        input_per_1m=10.0,
        cached_input_per_1m=1.0,
        output_per_1m=50.0,
        priority_input_per_1m=20.0,
        priority_cached_input_per_1m=2.0,
        priority_output_per_1m=100.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=20.0,
        long_context_cached_input_per_1m=2.0,
        long_context_output_per_1m=75.0,
    ),
    "gpt-6.2-sol": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.10,
        output_per_1m=10.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=0.20,
        long_context_output_per_1m=15.0,
    ),
    "gpt-6.1-sol": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.10,
        output_per_1m=10.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=0.20,
        long_context_output_per_1m=15.0,
    ),
    "gpt-6.1-terra": ModelPrice(
        input_per_1m=1.0,
        cached_input_per_1m=0.05,
        output_per_1m=5.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=2.0,
        long_context_cached_input_per_1m=0.10,
        long_context_output_per_1m=7.5,
    ),
    "gpt-6-sol": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.2,
        output_per_1m=10.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=0.4,
        long_context_output_per_1m=15.0,
    ),
    "gpt-6-luna": ModelPrice(
        input_per_1m=0.1,
        cached_input_per_1m=0.01,
        output_per_1m=0.5,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=0.2,
        long_context_cached_input_per_1m=0.02,
        long_context_output_per_1m=0.75,
    ),
    "gpt-5.6-sol": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=0.5,
        output_per_1m=30.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=10.0,
        long_context_cached_input_per_1m=1.0,
        long_context_output_per_1m=45.0,
    ),
    "gpt-5.6-terra": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.2,
        output_per_1m=12.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=0.4,
        long_context_output_per_1m=18.0,
    ),
    "gpt-5.6-luna": ModelPrice(
        input_per_1m=0.2,
        cached_input_per_1m=0.02,
        output_per_1m=1.2,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=0.4,
        long_context_cached_input_per_1m=0.04,
        long_context_output_per_1m=1.8,
    ),
    "gpt-5.5": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=0.5,
        output_per_1m=30.0,
        flex_input_per_1m=2.5,
        flex_cached_input_per_1m=0.25,
        flex_output_per_1m=15.0,
        priority_input_per_1m=12.5,
        priority_cached_input_per_1m=1.25,
        priority_output_per_1m=75.0,
    ),
    "gpt-5.5-pro": ModelPrice(
        input_per_1m=30.0,
        output_per_1m=180.0,
        flex_input_per_1m=15.0,
        flex_output_per_1m=90.0,
    ),
    "gpt-5.4": ModelPrice(
        input_per_1m=2.5,
        cached_input_per_1m=0.25,
        output_per_1m=15.0,
        priority_input_per_1m=5.0,
        priority_cached_input_per_1m=0.5,
        priority_output_per_1m=30.0,
        flex_input_per_1m=1.25,
        flex_cached_input_per_1m=0.125,
        flex_output_per_1m=7.5,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=5.0,
        long_context_cached_input_per_1m=0.5,
        long_context_output_per_1m=22.5,
    ),
    "gpt-5.4-mini": ModelPrice(
        input_per_1m=0.75,
        cached_input_per_1m=0.075,
        output_per_1m=4.5,
        flex_input_per_1m=0.375,
        flex_cached_input_per_1m=0.0375,
        flex_output_per_1m=2.25,
    ),
    "gpt-5.4-nano": ModelPrice(
        input_per_1m=0.20,
        cached_input_per_1m=0.02,
        output_per_1m=1.25,
        flex_input_per_1m=0.10,
        flex_cached_input_per_1m=0.01,
        flex_output_per_1m=0.625,
    ),
    "gpt-5.4-pro": ModelPrice(
        input_per_1m=30.0,
        output_per_1m=180.0,
        flex_input_per_1m=15.0,
        flex_output_per_1m=90.0,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=60.0,
        long_context_output_per_1m=270.0,
    ),
    "gpt-5.3-codex": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
        priority_input_per_1m=3.5,
        priority_cached_input_per_1m=0.35,
        priority_output_per_1m=28.0,
    ),
    "gpt-5.3": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
    ),
    "gpt-5.3-chat-latest": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
    ),
    "gpt-5.2": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
        priority_multiplier=2.0,
        flex_input_per_1m=0.875,
        flex_cached_input_per_1m=0.0875,
        flex_output_per_1m=7.0,
    ),
    "gpt-5.2-chat-latest": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
    ),
    "gpt-5.1": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_multiplier=2.0,
        flex_input_per_1m=0.625,
        flex_cached_input_per_1m=0.0625,
        flex_output_per_1m=5.0,
    ),
    "gpt-5.1-chat-latest": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
    ),
    "gpt-5": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_multiplier=2.0,
        flex_input_per_1m=0.625,
        flex_cached_input_per_1m=0.0625,
        flex_output_per_1m=5.0,
    ),
    "gpt-5-chat-latest": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
    ),
    "gpt-5.2-codex": ModelPrice(
        input_per_1m=1.75,
        cached_input_per_1m=0.175,
        output_per_1m=14.0,
        priority_input_per_1m=3.5,
        priority_cached_input_per_1m=0.35,
        priority_output_per_1m=28.0,
    ),
    "gpt-5.1-codex-max": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_input_per_1m=2.5,
        priority_cached_input_per_1m=0.25,
        priority_output_per_1m=20.0,
    ),
    "gpt-5.1-codex-mini": ModelPrice(
        input_per_1m=0.25,
        cached_input_per_1m=0.025,
        output_per_1m=2.0,
    ),
    "gpt-5.1-codex": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_input_per_1m=2.5,
        priority_cached_input_per_1m=0.25,
        priority_output_per_1m=20.0,
    ),
    "gpt-5-codex": ModelPrice(
        input_per_1m=1.25,
        cached_input_per_1m=0.125,
        output_per_1m=10.0,
        priority_input_per_1m=2.5,
        priority_cached_input_per_1m=0.25,
        priority_output_per_1m=20.0,
    ),
    "gpt-image-2": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
    "gpt-image-1.5": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
    "gpt-image-1": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
    "gpt-image-1-mini": ModelPrice(
        input_per_1m=5.0,
        cached_input_per_1m=2.0,
        output_per_1m=30.0,
    ),
    "gemini-4-neon": ModelPrice(
        input_per_1m=3.0,
        cached_input_per_1m=0.15,
        output_per_1m=15.0,
    ),
    "gemini-helium": ModelPrice(
        input_per_1m=0.5,
        cached_input_per_1m=0.05,
        output_per_1m=2.5,
    ),
    "gemini-4-hydrogen": ModelPrice(
        input_per_1m=0.5,
        cached_input_per_1m=0.05,
        output_per_1m=2.5,
    ),
    "gemini-3.5-flash-lite": ModelPrice(
        input_per_1m=0.1,
        cached_input_per_1m=0.025,
        output_per_1m=0.4,
    ),
    "gemini-3.1-flash-lite": ModelPrice(
        input_per_1m=0.1,
        cached_input_per_1m=0.025,
        output_per_1m=0.4,
    ),
    "grok-5-beta": ModelPrice(
        input_per_1m=1.0,
        cached_input_per_1m=0.10,
        output_per_1m=3.0,
        long_context_threshold_tokens=256_000,
        long_context_inclusive=True,
        long_context_input_per_1m=2.0,
        long_context_cached_input_per_1m=0.20,
        long_context_output_per_1m=6.0,
    ),
    "grok-4.7": ModelPrice(
        input_per_1m=2.0,
        cached_input_per_1m=0.50,
        output_per_1m=6.0,
        long_context_threshold_tokens=200_000,
        long_context_inclusive=True,
        long_context_input_per_1m=4.0,
        long_context_cached_input_per_1m=1.0,
        long_context_output_per_1m=12.0,
    ),
}

DEFAULT_MODEL_ALIASES: dict[str, str] = {
    "gpt-6.2-astra*": "gpt-6.2-astra",
    "gpt-6-astra*": "gpt-6-astra",
    **{
        f"{model}-{suffix}": model
        for model in ("gpt-6-sol", "gpt-6-luna", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.1-terra")
        for suffix in ("minimal", "low", "medium", "high", "xhigh", "fast")
    },
    **{
        f"{model}-{suffix}": model
        for model in (
            "gemini-4-neon",
            "gemini-helium",
            "gemini-4-hydrogen",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
        )
        for suffix in ("low", "medium", "high", "xhigh")
    },
    "gpt-5.6-sol*": "gpt-5.6-sol",
    "gpt-5.6-terra*": "gpt-5.6-terra",
    "gpt-5.6-luna*": "gpt-5.6-luna",
    "gpt-5.6*": "gpt-5.6-sol",
    "gpt-5.5-pro*": "gpt-5.5-pro",
    "gpt-5.5*": "gpt-5.5",
    "gpt-5.4-pro*": "gpt-5.4-pro",
    "gpt-5.4-mini*": "gpt-5.4-mini",
    "gpt-5.4-nano*": "gpt-5.4-nano",
    "gpt-5.4*": "gpt-5.4",
    "gpt-5.3-codex*": "gpt-5.3-codex",
    "gpt-5.3-chat-latest*": "gpt-5.3-chat-latest",
    "gpt-5.2-codex*": "gpt-5.2-codex",
    "gpt-5.2-chat-latest*": "gpt-5.2-chat-latest",
    "gpt-5.3*": "gpt-5.3",
    "gpt-5.1-chat-latest*": "gpt-5.1-chat-latest",
    "gpt-5.2*": "gpt-5.2",
    "gpt-5-chat-latest*": "gpt-5-chat-latest",
    "gpt-5.1*": "gpt-5.1",
    "gpt-5*": "gpt-5",
    "gpt-5.1-codex-max*": "gpt-5.1-codex-max",
    "gpt-5.1-codex-mini*": "gpt-5.1-codex-mini",
    "gpt-5.1-codex*": "gpt-5.1-codex",
    "gpt-5-codex*": "gpt-5-codex",
    "gpt-image-2*": "gpt-image-2",
    "gpt-image-1.5*": "gpt-image-1.5",
    "gpt-image-1-mini*": "gpt-image-1-mini",
    "gpt-image-1*": "gpt-image-1",
    "grok-4.7-latest": "grok-4.7",
}
