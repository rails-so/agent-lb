from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp

from app.core.anthropic import model_registry, models, parsing
from app.core.auth.refresh import RefreshError, TokenRefreshResult
from app.core.providers.grok import canonical_grok_model, is_grok_model
from app.core.providers.types import AccountMetadata, ProviderOAuthConfig
from app.core.usage import pricing as usage_pricing

GROK_CLI_PROVIDER_NAME = "grok_cli"
GROK_CLI_DEFAULT_PLAN = "grok-cli"
GROK_CLI_SEAT_XAI = "xai"
GROK_CLI_SEAT_CURSOR = "cursor"
GROK_CLI_VALID_SEAT_KINDS = frozenset({GROK_CLI_SEAT_XAI, GROK_CLI_SEAT_CURSOR})

GROK_CLI_BASELINE_MODELS: tuple[str, ...] = (
    "grok-4.7",
    "grok-4.6",
    "grok-4.5",
)

_TRUSTED_XAI_DOMAINS = ("x.ai", "grok.com")
_TRUSTED_CURSOR_DOMAINS = ("cursor.sh", "cursor.com")
_VALID_HOST_RE = re.compile(r"^[a-z0-9.-]+$")


def normalize_grok_cli_model(model: str) -> str:
    return canonical_grok_model(model)


def is_grok_cli_model(model: str | None) -> bool:
    return is_grok_model(model)


def is_trusted_grok_cli_origin(url: str, seat_kind: str) -> bool:
    cleaned = url.strip()
    if not cleaned or "\\" in cleaned or "%" in cleaned:
        return False
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username or parsed.password or parsed.port is not None:
        return False
    host = (parsed.hostname or "").lower()
    if not host or not _VALID_HOST_RE.fullmatch(host) or ".." in host:
        return False
    domains = _TRUSTED_CURSOR_DOMAINS if seat_kind == GROK_CLI_SEAT_CURSOR else _TRUSTED_XAI_DOMAINS
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


@dataclass(frozen=True, slots=True)
class GrokCliProvider:
    name: str = GROK_CLI_PROVIDER_NAME
    requires_id_token: bool = False
    model_registry: object = model_registry
    pricing: object = usage_pricing
    sse_parser: object = parsing
    request_normalizer: object = models
    access_token_refresh_interval_seconds: int | None = None

    def oauth_config(self) -> ProviderOAuthConfig:
        raise NotImplementedError("Grok CLI seats are imported from CLI credentials, not browser OAuth")

    async def refresh_access_token(
        self,
        refresh_token: str,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> TokenRefreshResult:
        del refresh_token, session
        raise RefreshError("refresh_unsupported", "Grok CLI seat tokens are renewed via CLI import.", False)

    def account_metadata_from_id_token(self, id_token: str | None) -> AccountMetadata:
        del id_token
        return AccountMetadata(account_id=None, email=None, plan_type=GROK_CLI_DEFAULT_PLAN)
