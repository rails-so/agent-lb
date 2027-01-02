from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import aiohttp
from anyio import CancelScope

from app.core.auth.refresh import RefreshError
from app.core.balancer.types import UpstreamError
from app.core.clients.http import HttpClientLease, acquire_http_client
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers.grok_cli import (
    GROK_CLI_PROVIDER_NAME,
    GROK_CLI_SEAT_CURSOR,
    GROK_CLI_SEAT_XAI,
)
from app.core.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    get_circuit_breaker_for_account,
)
from app.db.models import Account, AccountStatus, StickySessionKind
from app.modules.accounts.auth_manager import AccountNotOwnedError, AuthManager
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.grok_cli_support import (
    _MODELS_CACHE,
    build_grok_cli_upstream_headers,
    discover_grok_cli_models,
    extract_grok_cli_sticky_key,
    filter_grok_cli_response_headers,
    grok_cli_accounts_scope,
    grok_cli_repo_factory,
    log_grok_cli_request,
    parse_retry_after_seconds,
    scoped_grok_cli_account_ids,
    upstream_url_for_grok_cli_account,
)
from app.modules.proxy.load_balancer import LoadBalancer
from app.modules.proxy.runtime_state import AccountLease

logger = logging.getLogger(__name__)

MAX_ACCOUNT_ATTEMPTS = 4
_UNSERVABLE_STATUSES = frozenset({AccountStatus.DEACTIVATED, AccountStatus.REAUTH_REQUIRED, AccountStatus.PAUSED})
_TAIL_BYTES = 128 * 1024
__all__ = ["GrokCliGateway", "GrokCliGatewayError", "GrokCliOpenedAttempt", "_MODELS_CACHE"]


class GrokCliGatewayError(Exception):
    def __init__(self, status_code: int, message: str, *, code: str = "grok_cli_error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code


@dataclass(slots=True)
class GrokCliOpenedAttempt:
    account: Account
    response: aiohttp.ClientResponse
    response_cm: Any
    http_lease: HttpClientLease | None
    status_code: int
    headers: dict[str, str]
    media_type: str
    started_at: float
    session_id: str | None
    model: str
    transport: str
    account_lease: AccountLease | None
    circuit_breaker: CircuitBreaker | None
    circuit_probe: bool
    api_key: ApiKeyData | None
    finished: bool = False


class GrokCliGateway:
    def __init__(self) -> None:
        self._load_balancer = LoadBalancer(grok_cli_repo_factory)
        self._encryptor = TokenEncryptor()

    async def has_servable_accounts(
        self,
        api_key: ApiKeyData | None,
        *,
        seat_kind: str | None = None,
    ) -> bool:
        scoped = scoped_grok_cli_account_ids(api_key)
        async with grok_cli_repo_factory() as repos:
            accounts = await repos.accounts.list_accounts()
            for account in accounts:
                if account.provider != GROK_CLI_PROVIDER_NAME:
                    continue
                if account.status in _UNSERVABLE_STATUSES:
                    continue
                if scoped is not None and account.id not in scoped:
                    continue
                if seat_kind is not None and (account.seat_type or GROK_CLI_SEAT_XAI).lower() != seat_kind:
                    continue
                return True
        return False

    async def discover_models(self, api_key: ApiKeyData | None) -> list[str]:
        return await discover_grok_cli_models(api_key, lambda account_id: self._access_token_by_id(account_id, force=False))

    async def open_request(
        self,
        *,
        method: str,
        path: str,
        raw_body: bytes,
        inbound_headers: Mapping[str, str],
        model: str,
        api_key: ApiKeyData | None,
        parsed_body: Mapping[str, Any] | None = None,
        cursor_passthrough: bool = False,
        transport: str = "grok-cli",
    ) -> GrokCliOpenedAttempt:
        sticky_key, session_id = extract_grok_cli_sticky_key(inbound_headers, parsed_body)
        required_seat_kind = GROK_CLI_SEAT_CURSOR if cursor_passthrough else GROK_CLI_SEAT_XAI
        excluded: set[str] = set()
        refreshed: set[str] = set()
        last_error: GrokCliGatewayError | None = None
        retry_account: Account | None = None
        retry_lease: AccountLease | None = None
        selections = 0
        scoped = await self._scoped_ids_for_seat_kind(api_key, required_seat_kind)
        if not scoped:
            raise GrokCliGatewayError(
                503,
                "No Grok CLI seat is available for this request.",
                code="no_available_grok_cli_accounts",
            )
        while retry_account is not None or selections < MAX_ACCOUNT_ATTEMPTS:
            account_lease: AccountLease | None = None
            if retry_account is not None:
                account = retry_account
                account_lease = retry_lease
                retry_account = None
                retry_lease = None
            else:
                selections += 1
                selection = await self._load_balancer.select_account(
                    sticky_key=sticky_key,
                    sticky_kind=StickySessionKind.STICKY_THREAD if sticky_key else None,
                    model=model,
                    provider=GROK_CLI_PROVIDER_NAME,
                    account_ids=scoped,
                    exclude_account_ids=excluded,
                    routing_strategy=get_settings().grok_cli_routing_strategy,
                    hold_sticky_until_exhausted=True,
                    lease_kind="stream",
                )
                if selection.account is None:
                    if last_error is not None:
                        raise last_error
                    raise GrokCliGatewayError(
                        503,
                        selection.error_message or "No Grok CLI seat is available.",
                        code=selection.error_code or "no_available_grok_cli_accounts",
                    )
                account = selection.account
                account_lease = selection.lease

            circuit_breaker: CircuitBreaker | None = None
            circuit_probe = False
            http_lease: HttpClientLease | None = None
            handed_off = False
            started_at = time.monotonic()
            try:
                try:
                    token = await self._access_token_by_id(account.id, force=account.id in refreshed)
                except GrokCliGatewayError as exc:
                    last_error = exc
                    excluded.add(account.id)
                    continue
                circuit_breaker = get_circuit_breaker_for_account(
                    account.id, get_settings(), provider=GROK_CLI_PROVIDER_NAME
                )
                if circuit_breaker is not None:
                    try:
                        circuit_probe = await circuit_breaker.pre_call_check()
                    except CircuitBreakerOpenError:
                        last_error = GrokCliGatewayError(
                            503, "Grok CLI seat circuit breaker is open.", code="upstream_circuit_open"
                        )
                        excluded.add(account.id)
                        continue
                url = upstream_url_for_grok_cli_account(account, path, cursor_passthrough=cursor_passthrough)
                headers = build_grok_cli_upstream_headers(inbound_headers, token)
                settings = get_settings()
                timeout = aiohttp.ClientTimeout(
                    total=settings.proxy_request_budget_seconds,
                    connect=settings.upstream_connect_timeout_seconds,
                )
                http_lease = await acquire_http_client()
                cm = http_lease.client.session.request(method, url, data=raw_body, headers=headers, timeout=timeout)
                try:
                    response = await cm.__aenter__()
                except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                    await self._load_balancer.record_error(account)
                    if circuit_breaker is not None:
                        await circuit_breaker.record_failure(exc)
                    await log_grok_cli_request(
                        account=account,
                        model=model,
                        status="error",
                        upstream_status=None,
                        latency_ms=int((time.monotonic() - started_at) * 1000),
                        session_id=session_id,
                        transport=transport,
                        error_code="upstream_connection_error",
                        tail=b"",
                    )
                    last_error = GrokCliGatewayError(
                        502, f"Grok CLI upstream connection error: {type(exc).__name__}", code="upstream_connection_error"
                    )
                    excluded.add(account.id)
                    continue

                if response.status == 429:
                    body_preview = await response.text()
                    retry_after = parse_retry_after_seconds(response.headers)
                    await cm.__aexit__(None, None, None)
                    err: UpstreamError = {"message": body_preview[:300] or "rate limited"}
                    if retry_after is not None:
                        err["resets_in_seconds"] = int(retry_after)
                    await self._load_balancer.mark_rate_limit(account, err)
                    await log_grok_cli_request(
                        account=account,
                        model=model,
                        status="error",
                        upstream_status=429,
                        latency_ms=int((time.monotonic() - started_at) * 1000),
                        session_id=session_id,
                        transport=transport,
                        error_code="rate_limit_exceeded",
                        tail=body_preview.encode("utf-8", "replace"),
                    )
                    last_error = GrokCliGatewayError(429, "Grok CLI seat rate limited.", code="rate_limit_exceeded")
                    excluded.add(account.id)
                    continue

                if response.status == 401:
                    body_preview = await response.text()
                    await cm.__aexit__(None, None, None)
                    await self._load_balancer.record_error(account)
                    await log_grok_cli_request(
                        account=account,
                        model=model,
                        status="error",
                        upstream_status=401,
                        latency_ms=int((time.monotonic() - started_at) * 1000),
                        session_id=session_id,
                        transport=transport,
                        error_code="upstream_auth_error",
                        tail=body_preview.encode("utf-8", "replace"),
                    )
                    last_error = GrokCliGatewayError(
                        401, "Grok CLI seat rejected authentication.", code="upstream_auth_error"
                    )
                    if account.id not in refreshed:
                        refreshed.add(account.id)
                        retry_account = account
                        retry_lease = account_lease
                        account_lease = None
                        continue
                    excluded.add(account.id)
                    continue

                if response.status >= 500:
                    body_preview = await response.text()
                    await cm.__aexit__(None, None, None)
                    await self._load_balancer.record_error(account)
                    err_5xx = GrokCliGatewayError(
                        response.status,
                        body_preview[:300] or f"Grok CLI upstream error ({response.status}).",
                        code=f"upstream_{response.status}",
                    )
                    if circuit_breaker is not None:
                        await circuit_breaker.record_failure(err_5xx)
                    await log_grok_cli_request(
                        account=account,
                        model=model,
                        status="error",
                        upstream_status=response.status,
                        latency_ms=int((time.monotonic() - started_at) * 1000),
                        session_id=session_id,
                        transport=transport,
                        error_code=f"upstream_{response.status}",
                        tail=body_preview.encode("utf-8", "replace"),
                    )
                    last_error = err_5xx
                    excluded.add(account.id)
                    continue

                handed_off = True
                media_type = response.headers.get("content-type") or "application/json"
                return GrokCliOpenedAttempt(
                    account=account,
                    response=response,
                    response_cm=cm,
                    http_lease=http_lease,
                    status_code=response.status,
                    headers=filter_grok_cli_response_headers(response.headers),
                    media_type=media_type,
                    started_at=started_at,
                    session_id=session_id,
                    model=model,
                    transport=transport,
                    account_lease=account_lease,
                    circuit_breaker=circuit_breaker,
                    circuit_probe=circuit_probe,
                    api_key=api_key,
                )
            finally:
                if not handed_off:
                    with CancelScope(shield=True):
                        if http_lease is not None:
                            await http_lease.close()
                        await self._release(account_lease, circuit_breaker, circuit_probe)
        raise last_error or GrokCliGatewayError(
            503, "No Grok CLI seat could serve this request.", code="no_available_grok_cli_accounts"
        )

    async def finish(
        self,
        attempt: GrokCliOpenedAttempt,
        *,
        tail: bytes,
        failed: bool = False,
    ) -> None:
        if attempt.finished:
            return
        attempt.finished = True
        try:
            with CancelScope(shield=True):
                await attempt.response_cm.__aexit__(None, None, None)
                if attempt.http_lease is not None:
                    await attempt.http_lease.close()
                    attempt.http_lease = None
            if not failed and attempt.status_code < 400:
                await self._load_balancer.record_success(attempt.account)
                if attempt.circuit_breaker is not None:
                    await attempt.circuit_breaker.record_success()
            elif failed:
                await self._load_balancer.record_error(attempt.account)
                if attempt.circuit_breaker is not None:
                    await attempt.circuit_breaker.record_failure(
                        GrokCliGatewayError(attempt.status_code, "Grok CLI stream failed.", code="stream_failed")
                    )
            await log_grok_cli_request(
                account=attempt.account,
                model=attempt.model,
                status="error" if (failed or attempt.status_code >= 400) else "success",
                upstream_status=attempt.status_code,
                latency_ms=int((time.monotonic() - attempt.started_at) * 1000),
                session_id=attempt.session_id,
                transport=attempt.transport,
                error_code=f"upstream_{attempt.status_code}" if (failed or attempt.status_code >= 400) else None,
                tail=tail[-_TAIL_BYTES:],
            )
        finally:
            with CancelScope(shield=True):
                probe = attempt.circuit_probe
                attempt.circuit_probe = False
                lease = attempt.account_lease
                attempt.account_lease = None
                await self._release(lease, attempt.circuit_breaker, probe)

    async def _scoped_ids_for_seat_kind(self, api_key: ApiKeyData | None, seat_kind: str) -> set[str]:
        base_scope = scoped_grok_cli_account_ids(api_key)
        async with grok_cli_repo_factory() as repos:
            accounts = await repos.accounts.list_accounts()
            return {
                account.id
                for account in accounts
                if account.provider == GROK_CLI_PROVIDER_NAME
                and account.status not in _UNSERVABLE_STATUSES
                and (base_scope is None or account.id in base_scope)
                and (account.seat_type or GROK_CLI_SEAT_XAI).lower() == seat_kind
            }

    async def _access_token_by_id(self, account_id: str, *, force: bool) -> str:
        try:
            async with grok_cli_repo_factory() as repos:
                latest = await repos.accounts.get_by_id(account_id)
                if latest is None:
                    raise GrokCliGatewayError(503, "Selected Grok CLI seat no longer exists.", code="account_gone")
                manager = AuthManager(repos.accounts, refresh_repo_factory=grok_cli_accounts_scope)
                fresh = await manager.ensure_fresh(latest, force=force)
                return self._encryptor.decrypt(fresh.access_token_encrypted)
        except AccountNotOwnedError as exc:
            raise GrokCliGatewayError(
                503, "Grok CLI seat is owned by another agent-lb instance.", code="account_not_owned"
            ) from exc
        except RefreshError as exc:
            raise GrokCliGatewayError(503, "Grok CLI seat token refresh failed.", code=exc.code) from exc

    async def _release(
        self,
        lease: AccountLease | None,
        circuit_breaker: CircuitBreaker | None,
        circuit_probe: bool,
    ) -> None:
        if circuit_probe and circuit_breaker is not None:
            await circuit_breaker.release_half_open_probe()
        if lease is not None:
            await self._load_balancer.release_account_lease(lease)
