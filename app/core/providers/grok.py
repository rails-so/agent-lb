from __future__ import annotations

from dataclasses import dataclass

import aiohttp

from app.core.anthropic import model_registry, models, parsing
from app.core.auth.refresh import TokenRefreshResult
from app.core.model_aliases import resolve_model
from app.core.providers.api_key_refresh import echo_api_key_refresh
from app.core.providers.types import AccountMetadata, ProviderOAuthConfig
from app.core.usage import pricing as usage_pricing

GROK_PROVIDER_NAME = "grok"
GROK_DEFAULT_PLAN = "grok-api"

GROK_LISTED_MODELS: tuple[str, ...] = (
    "grok-5-beta",
    "grok-4.7",
)

GROK_MODEL_ALIASES: dict[str, str] = {
    "grok-4.7-latest": "grok-4.7",
}


def canonical_grok_model(model: str) -> str:
    resolved = resolve_model(model.strip())
    normalized = resolved.strip().lower()
    return GROK_MODEL_ALIASES.get(normalized, normalized)


def is_grok_model(model: str | None) -> bool:
    if not isinstance(model, str) or not model.strip():
        return False
    return canonical_grok_model(model).startswith("grok-")


@dataclass(frozen=True, slots=True)
class GrokModelSpec:
    display_name: str
    context_length: int
    max_output_tokens: int
    supports_reasoning: bool = True
    supports_images: bool = True


GROK_MODEL_SPECS: dict[str, GrokModelSpec] = {
    "grok-5-beta": GrokModelSpec(
        display_name="Grok 5 Beta",
        context_length=576_000,
        max_output_tokens=128_000,
    ),
    "grok-4.7": GrokModelSpec(
        display_name="Grok 4.7",
        context_length=500_000,
        max_output_tokens=128_000,
    ),
}


@dataclass(frozen=True, slots=True)
class GrokProvider:
    name: str = GROK_PROVIDER_NAME
    requires_id_token: bool = False
    model_registry: object = model_registry
    pricing: object = usage_pricing
    sse_parser: object = parsing
    request_normalizer: object = models
    access_token_refresh_interval_seconds: int | None = None

    def oauth_config(self) -> ProviderOAuthConfig:
        raise NotImplementedError("Grok API accounts are imported with API keys, not OAuth")

    async def refresh_access_token(
        self,
        refresh_token: str,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> TokenRefreshResult:
        del session
        return echo_api_key_refresh(refresh_token, plan_type=GROK_DEFAULT_PLAN)

    def account_metadata_from_id_token(self, id_token: str | None) -> AccountMetadata:
        del id_token
        return AccountMetadata(account_id=None, email=None, plan_type=GROK_DEFAULT_PLAN)
