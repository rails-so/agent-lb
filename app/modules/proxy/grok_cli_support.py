from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

import aiohttp

from app.core.clients.http import lease_http_session
from app.core.clients.proxy_transport_helpers import filter_inbound_headers
from app.core.config.settings import get_settings
from app.core.providers.grok_cli import (
    GROK_CLI_BASELINE_MODELS,
    GROK_CLI_PROVIDER_NAME,
    GROK_CLI_SEAT_CURSOR,
    GROK_CLI_SEAT_XAI,
    is_trusted_grok_cli_origin,
)
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyData, ApiKeyUsageReservationData
from app.modules.proxy.repo_bundle import ProxyRepositories
from app.modules.proxy.reservations import release_reservation
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.quota_planner.repository import QuotaPlannerRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

logger = logging.getLogger(__name__)

_DROP_REQUEST_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "api-key",
        "x-goog-api-key",
        "cookie",
        "x-real-ip",
        "host",
        "content-length",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_DROP_RESPONSE_HEADERS = frozenset(
    {
        "content-length",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "set-cookie",
    }
)
_STICKY_HEADERS = (
    "x-agent-lb-thread",
    "session-id",
    "session_id",
    "x-session-id",
    "thread-id",
    "thread_id",
    "x-thread-id",
    "x-cursor-conversation-id",
    "conversation-id",
)


@asynccontextmanager
async def grok_cli_repo_factory() -> AsyncIterator[ProxyRepositories]:
    async with get_background_session() as session:
        yield ProxyRepositories(
            accounts=AccountsRepository(session),
            usage=UsageRepository(session),
            request_logs=RequestLogsRepository(session),
            sticky_sessions=StickySessionsRepository(session),
            api_keys=ApiKeysRepository(session),
            additional_usage=AdditionalUsageRepository(session),
            quota_planner=QuotaPlannerRepository(session),
        )


@asynccontextmanager
async def grok_cli_accounts_scope() -> AsyncIterator[AccountsRepository]:
    async with grok_cli_repo_factory() as repos:
        yield repos.accounts


def scoped_grok_cli_account_ids(api_key: ApiKeyData | None) -> set[str] | None:
    if api_key is None or not api_key.account_assignment_scope_enabled:
        return None
    return set(api_key.assigned_account_ids)


def extract_grok_cli_sticky_key(
    headers: Mapping[str, str],
    body: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    lower = {k.lower(): v for k, v in headers.items()}
    for name in _STICKY_HEADERS:
        raw = lower.get(name, "").strip()
        if raw:
            return f"grok_cli:{raw[:128]}", raw[:128]
    if isinstance(body, Mapping):
        for field in ("prompt_cache_key", "session_id", "thread_id"):
            val = body.get(field)
            if isinstance(val, str) and val.strip():
                cleaned = val.strip()[:128]
                return f"grok_cli:{cleaned}", cleaned
    return None, None


def build_grok_cli_upstream_headers(inbound: Mapping[str, str], access_token: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in filter_inbound_headers(inbound).items():
        lk = key.lower()
        if lk in _DROP_REQUEST_HEADERS or lk.startswith("x-agent-lb-"):
            continue
        headers[key] = value
    headers["Authorization"] = f"Bearer {access_token}"
    return headers


def filter_grok_cli_response_headers(upstream_headers: Mapping[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in upstream_headers.items()
        if key.lower() not in _DROP_RESPONSE_HEADERS
    }


def parse_retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    return value if value > 0 else None


def _extract_usage_from_json_text(text: str) -> tuple[int | None, int | None]:
    try:
        payload = json.loads(text)
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    response = payload.get("response") if isinstance(payload.get("response"), dict) else None
    message = payload.get("message") if isinstance(payload.get("message"), dict) else None
    usage = (
        (response.get("usage") if response else None)
        or (message.get("usage") if message else None)
        or payload.get("usage")
    )
    if not isinstance(usage, dict):
        return None, None
    inp = usage.get("input_tokens") if isinstance(usage.get("input_tokens"), int) else usage.get("prompt_tokens")
    out = (
        usage.get("output_tokens")
        if isinstance(usage.get("output_tokens"), int)
        else usage.get("completion_tokens")
    )
    return (inp if isinstance(inp, int) else None), (out if isinstance(out, int) else None)


def parse_grok_cli_usage_from_tail(tail: bytes) -> tuple[int | None, int | None]:
    text = tail.decode("utf-8", "replace").strip()
    if not text:
        return None, None
    if text.startswith("{"):
        return _extract_usage_from_json_text(text)
    input_tokens: int | None = None
    output_tokens: int | None = None
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        inp, out = _extract_usage_from_json_text(line[5:].strip())
        if inp is not None:
            input_tokens = inp
        if out is not None:
            output_tokens = out
    return input_tokens, output_tokens


class GrokCliUsageTracker:
    _MAX_LINE_BYTES = 4 * 1024 * 1024

    def __init__(self) -> None:
        self._buf = bytearray()
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buf.extend(chunk)
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > self._MAX_LINE_BYTES:
                    del self._buf[: len(self._buf) - self._MAX_LINE_BYTES]
                break
            line = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            self._consume_line(line)

    def finalize(self) -> tuple[int | None, int | None]:
        if self._buf:
            self._consume_line(bytes(self._buf))
            self._buf.clear()
        return self.input_tokens, self.output_tokens

    def _consume_line(self, raw_line: bytes) -> None:
        if b"usage" not in raw_line:
            return
        text = raw_line.decode("utf-8", "replace").strip()
        if text.startswith("data:"):
            text = text[5:].strip()
        if not text.startswith("{"):
            return
        inp, out = _extract_usage_from_json_text(text)
        if inp is not None:
            self.input_tokens = inp
        if out is not None:
            self.output_tokens = out


def upstream_url_for_grok_cli_account(account: Account, path: str, *, cursor_passthrough: bool) -> str:
    settings = get_settings()
    origin = (account.workspace_label or "").strip().rstrip("/")
    if cursor_passthrough:
        base = (
            origin
            if origin and is_trusted_grok_cli_origin(origin, GROK_CLI_SEAT_CURSOR)
            else settings.grok_cli_cursor_upstream_base_url.rstrip("/")
        )
    else:
        base = (
            origin
            if origin and is_trusted_grok_cli_origin(origin, GROK_CLI_SEAT_XAI)
            else settings.grok_cli_upstream_base_url.rstrip("/")
        )
    return f"{base}/{path.lstrip('/')}"


async def safe_read_error_text(response: aiohttp.ClientResponse) -> str:
    try:
        raw = await response.read()
        return raw.decode("utf-8", "replace")
    except (aiohttp.ClientError, TimeoutError, OSError):
        return ""


async def settle_grok_cli_reservation(
    reservation: ApiKeyUsageReservationData | None,
    *,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    succeeded: bool,
    fallback_input_tokens: int = 0,
) -> None:
    if reservation is None:
        return
    try:
        has_observed = bool(input_tokens or output_tokens)
        if not has_observed:
            if succeeded and fallback_input_tokens > 0:
                input_tokens = fallback_input_tokens
                output_tokens = 0
            else:
                await release_reservation(reservation)
                return
        async with get_background_session() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            await service.finalize_usage_reservation(
                reservation.reservation_id,
                model=model,
                input_tokens=int(input_tokens or 0),
                output_tokens=int(output_tokens or 0),
                cached_input_tokens=0,
                service_tier=None,
            )
    except Exception:
        logger.warning("grok_cli_reservation_settle_failed", exc_info=True)


async def log_grok_cli_request(
    *,
    account: Account,
    model: str,
    status: str,
    upstream_status: int | None,
    latency_ms: int,
    session_id: str | None,
    transport: str,
    error_code: str | None,
    tail: bytes,
    api_key_id: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> None:
    try:
        if input_tokens is None and output_tokens is None:
            input_tokens, output_tokens = parse_grok_cli_usage_from_tail(tail)
        async with get_background_session() as session:
            await RequestLogsRepository(session).add_log(
                account_id=account.id,
                request_id=str(uuid.uuid4()),
                model=model or "grok-cli",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=latency_ms,
                status=status,
                error_code=error_code,
                api_key_id=api_key_id,
                session_id=session_id,
                transport=transport,
                provider=GROK_CLI_PROVIDER_NAME,
                upstream_status_code=upstream_status,
            )
    except Exception:
        logger.warning("grok_cli_request_log_failed", exc_info=True)


_UNSERVABLE_STATUSES = frozenset({AccountStatus.DEACTIVATED, AccountStatus.REAUTH_REQUIRED, AccountStatus.PAUSED})
_MODELS_CACHE: dict[tuple[str, frozenset[str] | None], tuple[float, list[str]]] = {}
_MODELS_LOCK = asyncio.Lock()


async def discover_grok_cli_models(
    api_key: ApiKeyData | None,
    token_loader: Callable[[str], Awaitable[str]],
) -> list[str]:
    settings = get_settings()
    ttl = settings.grok_cli_model_discovery_ttl_seconds
    scoped = scoped_grok_cli_account_ids(api_key)
    cache_key = (settings.grok_cli_upstream_base_url.rstrip("/"), frozenset(scoped) if scoped is not None else None)
    now = time.monotonic()
    cached = _MODELS_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < ttl:
        return list(cached[1])
    async with _MODELS_LOCK:
        now = time.monotonic()
        cached = _MODELS_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < ttl:
            return list(cached[1])
        discovered: list[str] = list(GROK_CLI_BASELINE_MODELS)
        seen = set(discovered)
        async with grok_cli_repo_factory() as repos:
            candidates = [
                account
                for account in await repos.accounts.list_accounts()
                if account.provider == GROK_CLI_PROVIDER_NAME
                and account.status not in _UNSERVABLE_STATUSES
                and (scoped is None or account.id in scoped)
                and (account.seat_type or GROK_CLI_SEAT_XAI).lower() != GROK_CLI_SEAT_CURSOR
            ]
            selected_account_id = candidates[0].id if candidates else None
            selected_url = (
                upstream_url_for_grok_cli_account(candidates[0], "v1/models", cursor_passthrough=False)
                if candidates
                else None
            )
        if selected_account_id is not None and selected_url is not None:
            try:
                token = await token_loader(selected_account_id)
                timeout = aiohttp.ClientTimeout(total=5.0)
                async with lease_http_session() as session:
                    async with session.get(
                        selected_url,
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                        timeout=timeout,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status == 200:
                            payload = await resp.json(content_type=None)
                            items = payload.get("data") if isinstance(payload, dict) else None
                            if isinstance(items, list):
                                for item in items:
                                    mid = item.get("id") if isinstance(item, dict) else None
                                    if isinstance(mid, str) and mid.strip() and mid not in seen:
                                        discovered.append(mid.strip())
                                        seen.add(mid.strip())
            except Exception:
                logger.debug("grok_cli_model_discovery_skipped", exc_info=True)
        _MODELS_CACHE[cache_key] = (time.monotonic(), discovered)
        return list(discovered)
