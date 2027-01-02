from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any

import aiohttp
from sqlalchemy import update

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers.grok_cli import (
    GROK_CLI_PROVIDER_NAME,
    GROK_CLI_SEAT_CURSOR,
    is_trusted_grok_cli_origin,
)
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.pools.grok_weekly import usage_reading
from app.modules.pools.seat_quota import parse_seat_timestamp
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.usage.repository import UsageRepository

logger = logging.getLogger(__name__)

GROK_CLI_WEEKLY_WINDOW = "secondary"
GROK_CLI_WEEKLY_WINDOW_MINUTES = 7 * 24 * 60
_UNPROBEABLE_STATUSES = frozenset({AccountStatus.DEACTIVATED, AccountStatus.PAUSED, AccountStatus.REAUTH_REQUIRED})


def _billing_endpoint_for_account(account: Account) -> tuple[str, str]:
    settings = get_settings()
    seat_kind = (account.seat_type or "xai").strip().lower()
    origin = (account.workspace_label or "").strip().rstrip("/")
    if seat_kind == GROK_CLI_SEAT_CURSOR:
        base = (
            origin
            if origin and is_trusted_grok_cli_origin(origin, GROK_CLI_SEAT_CURSOR)
            else settings.grok_cli_cursor_upstream_base_url.rstrip("/")
        )
        return f"{base}/aiserver.v1.DashboardService/GetSandUsageStatus", "grok_cli:cursor"
    base = (
        origin
        if origin and is_trusted_grok_cli_origin(origin, "xai")
        else settings.grok_cli_upstream_base_url.rstrip("/")
    )
    return f"{base}/v1/billing?format=credits", "grok_cli:xai"


async def probe_grok_cli_cursor_status(account: Account, access_token: str) -> int:
    endpoint, _ = _billing_endpoint_for_account(account)
    timeout = aiohttp.ClientTimeout(total=15.0)
    headers = {
        "content-type": "application/json",
        "connect-protocol-version": "1",
        "authorization": f"Bearer {access_token}",
        "x-cursor-client-type": "sand",
        "x-sand-box-namespace": "prod",
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(
            endpoint,
            data=b"{}",
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        ) as response:
            return response.status


async def fetch_grok_cli_account_reading(
    account: Account,
    access_token: str,
    *,
    session: aiohttp.ClientSession,
    now: datetime | None = None,
) -> dict[str, Any]:
    endpoint, source = _billing_endpoint_for_account(account)
    timeout = aiohttp.ClientTimeout(total=15.0)
    if source == "grok_cli:cursor":
        headers = {
            "content-type": "application/json",
            "connect-protocol-version": "1",
            "authorization": f"Bearer {access_token}",
            "x-cursor-client-type": "sand",
            "x-sand-box-namespace": "prod",
        }
        async with session.post(
            endpoint,
            data=b"{}",
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            body = await response.json(content_type=None)
    else:
        headers = {
            "accept": "application/json",
            "authorization": f"Bearer {access_token}",
        }
        async with session.get(
            endpoint,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            body = await response.json(content_type=None)
    if not isinstance(body, dict):
        raise ValueError("invalid_grok_cli_quota_payload")
    return usage_reading(body, now or datetime.now(timezone.utc), source)


def _finite_percent(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    numeric = float(value)
    if not math.isfinite(numeric):
        return None
    return max(0.0, min(100.0, numeric))


async def sync_grok_cli_accounts_quota(*, now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    encryptor = TokenEncryptor()
    updated = 0
    async with get_background_session() as db_session:
        accounts_repo = AccountsRepository(db_session)
        usage_repo = UsageRepository(db_session)
        accounts = [
            account
            for account in await accounts_repo.list_accounts()
            if account.provider == GROK_CLI_PROVIDER_NAME and account.status not in _UNPROBEABLE_STATUSES
        ]
        if not accounts:
            return 0
        async with aiohttp.ClientSession() as http_session:
            for account in accounts:
                try:
                    token = encryptor.decrypt(account.access_token_encrypted)
                    reading = await fetch_grok_cli_account_reading(account, token, session=http_session, now=current)
                except Exception as exc:
                    logger.warning(
                        "grok_cli_quota_probe_failed account_id=%s error=%s",
                        account.id,
                        type(exc).__name__,
                    )
                    continue
                used_percent = _finite_percent(reading.get("usedPercent"))
                resets_dt = parse_seat_timestamp(reading.get("resetsAt"))
                reset_at = int(resets_dt.timestamp()) if resets_dt is not None else None
                exhausted = reading.get("hasAvailableUsage") is False or (
                    used_percent is not None
                    and used_percent >= 100.0
                    and (resets_dt is None or resets_dt > current)
                )
                if used_percent is not None:
                    await usage_repo.add_entry(
                        account.id,
                        used_percent,
                        provider=GROK_CLI_PROVIDER_NAME,
                        window=GROK_CLI_WEEKLY_WINDOW,
                        reset_at=reset_at,
                        window_minutes=GROK_CLI_WEEKLY_WINDOW_MINUTES,
                    )
                latest = await accounts_repo.reload_by_id(account.id)
                if latest is None or latest.status in _UNPROBEABLE_STATUSES:
                    continue
                if exhausted and latest.status != AccountStatus.QUOTA_EXCEEDED:
                    await db_session.execute(
                        update(Account)
                        .where(Account.id == latest.id, Account.status.not_in(_UNPROBEABLE_STATUSES))
                        .values(
                            status=AccountStatus.QUOTA_EXCEEDED,
                            deactivation_reason="grok_cli_weekly_quota_exhausted",
                            reset_at=reset_at,
                        )
                    )
                    await db_session.commit()
                elif not exhausted and latest.status == AccountStatus.QUOTA_EXCEEDED:
                    await db_session.execute(
                        update(Account)
                        .where(Account.id == latest.id, Account.status == AccountStatus.QUOTA_EXCEEDED)
                        .values(
                            status=AccountStatus.ACTIVE,
                            deactivation_reason=None,
                            reset_at=None,
                        )
                    )
                    await db_session.commit()
                updated += 1
    if updated > 0:
        get_account_selection_cache().invalidate()
    return updated
