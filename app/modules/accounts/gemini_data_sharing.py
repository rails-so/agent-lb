from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiohttp
from sqlalchemy import update

from app.core.audit.service import AuditService
from app.core.clients.code_assist import (
    CodeAssistError,
    get_code_assist_global_user_setting,
    parse_data_sharing_state,
    resolve_code_assist_project,
    set_code_assist_global_user_setting,
)
from app.core.clients.http import close_http_client, init_http_client
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers import GEMINI_PROVIDER_NAME, normalize_provider_name
from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.auth_manager import AuthManager, is_locally_owned
from app.modules.accounts.repository import AccountsRepository

logger = logging.getLogger(__name__)

DATA_SHARING_OFF = "off"
DATA_SHARING_ON = "on"
DATA_SHARING_UNKNOWN = "unknown"
DATA_SHARING_STATES = frozenset({DATA_SHARING_OFF, DATA_SHARING_ON, DATA_SHARING_UNKNOWN})
DATA_SHARING_CHECK_INTERVAL_SECONDS = 86_400
DATA_SHARING_RETRY_INTERVAL_SECONDS = 3_600
DATA_SHARING_TIMEOUT_SECONDS = 10.0
DATA_SHARING_CALL_TIMEOUT_SECONDS = 5.0

_SKIPPED_STATUSES = frozenset({AccountStatus.REAUTH_REQUIRED, AccountStatus.DEACTIVATED, AccountStatus.PAUSED})
_BACKGROUND_TASKS: set[asyncio.Task[object]] = set()


@dataclass(frozen=True, slots=True)
class DataSharingRecheckOutcome:
    before: str
    after: str
    changed: bool


def normalize_data_sharing_state(provider: str, raw: str | None) -> str | None:
    if normalize_provider_name(provider) != GEMINI_PROVIDER_NAME:
        return None
    if raw in DATA_SHARING_STATES:
        return raw
    return DATA_SHARING_UNKNOWN


def data_sharing_check_due(account: Account, *, now: datetime | None = None) -> bool:
    if normalize_provider_name(account.provider) != GEMINI_PROVIDER_NAME:
        return False
    if account.data_sharing_checked_at is None:
        return True
    current = to_utc_naive(now) if now is not None else utcnow()
    last_checked = to_utc_naive(account.data_sharing_checked_at)
    unclear_after_write = (
        account.data_sharing_state == DATA_SHARING_UNKNOWN and account.data_sharing_last_set_at is not None
    )
    interval = (
        DATA_SHARING_CHECK_INTERVAL_SECONDS
        if account.data_sharing_state == DATA_SHARING_OFF or unclear_after_write
        else DATA_SHARING_RETRY_INTERVAL_SECONDS
    )
    return (current - last_checked).total_seconds() >= interval


def _extract_project_id(payload: Mapping[str, object]) -> str | None:
    raw = payload.get("cloudaicompanionProject")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


async def _persist_data_sharing(
    account_id: str,
    state: str,
    checked_at: datetime,
    *,
    last_set_at: datetime | None = None,
    clear_last_set: bool = False,
) -> None:
    values: dict[str, object] = {"data_sharing_state": state, "data_sharing_checked_at": checked_at}
    if last_set_at is not None:
        values["data_sharing_last_set_at"] = last_set_at
    elif clear_last_set:
        values["data_sharing_last_set_at"] = None
    try:
        async with get_background_session() as session:
            await session.execute(update(Account).where(Account.id == account_id).values(**values))
            await session.commit()
    except Exception as exc:
        logger.warning(
            "Gemini data sharing state persist failed account_id=%s error_type=%s",
            account_id,
            exc.__class__.__name__,
        )


async def _resolve_project_for_setting(
    access_token: str,
    workspace_id: str | None,
    *,
    http_session: aiohttp.ClientSession | None = None,
) -> str:
    if workspace_id and workspace_id.strip():
        return workspace_id.strip()
    try:
        payload = await get_code_assist_global_user_setting(
            access_token,
            session=http_session,
            timeout_seconds=DATA_SHARING_CALL_TIMEOUT_SECONDS,
        )
        discovered = _extract_project_id(payload)
        if discovered:
            return discovered
    except CodeAssistError:
        pass
    return await resolve_code_assist_project(access_token, session=http_session)


def schedule_gemini_data_sharing_on_connect(
    account_id: str,
    access_token: str,
    *,
    workspace_id: str | None = None,
) -> asyncio.Task[str]:
    task: asyncio.Task[str] = asyncio.create_task(
        disable_gemini_data_sharing_on_connect(account_id, access_token, workspace_id=workspace_id),
        name=f"gemini-data-sharing-connect:{account_id}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def wait_for_pending_connect_tasks() -> None:
    if _BACKGROUND_TASKS:
        await asyncio.gather(*tuple(_BACKGROUND_TASKS), return_exceptions=True)


async def disable_gemini_data_sharing_on_connect(
    account_id: str,
    access_token: str,
    *,
    workspace_id: str | None = None,
    now: datetime | None = None,
    http_session: aiohttp.ClientSession | None = None,
) -> str:
    checked_at = to_utc_naive(now) if now is not None else utcnow()
    try:
        async with asyncio.timeout(DATA_SHARING_TIMEOUT_SECONDS):
            project_id = await _resolve_project_for_setting(
                access_token,
                workspace_id,
                http_session=http_session,
            )
            await set_code_assist_global_user_setting(
                access_token,
                project_id=project_id,
                opt_in=False,
                session=http_session,
                timeout_seconds=DATA_SHARING_CALL_TIMEOUT_SECONDS,
            )
            readback = await get_code_assist_global_user_setting(
                access_token,
                session=http_session,
                timeout_seconds=DATA_SHARING_CALL_TIMEOUT_SECONDS,
            )
            state = parse_data_sharing_state(readback)
    except Exception as exc:
        logger.warning(
            "Gemini data sharing setup on connect failed account_id=%s error_type=%s",
            account_id,
            exc.__class__.__name__,
        )
        await _persist_data_sharing(account_id, DATA_SHARING_UNKNOWN, checked_at, clear_last_set=True)
        return DATA_SHARING_UNKNOWN

    await _persist_data_sharing(
        account_id,
        state,
        checked_at,
        last_set_at=checked_at if state != DATA_SHARING_ON else None,
        clear_last_set=state == DATA_SHARING_ON,
    )
    await AuditService.log(
        "gemini_data_sharing_connect_set",
        details={"account_id": account_id, "state": state},
    )
    return state


async def recheck_gemini_data_sharing(
    account: Account,
    access_token: str,
    *,
    now: datetime | None = None,
    force: bool = False,
    http_session: aiohttp.ClientSession | None = None,
) -> DataSharingRecheckOutcome | None:
    if normalize_provider_name(account.provider) != GEMINI_PROVIDER_NAME:
        return None
    checked_at = to_utc_naive(now) if now is not None else utcnow()
    if not force and not data_sharing_check_due(account, now=checked_at):
        return None

    before = DATA_SHARING_UNKNOWN
    after = DATA_SHARING_UNKNOWN
    discovered_project: str | None = None
    needs_disable = False
    confirmed_on = False
    attempted_disable = False
    wrote_disable = False
    had_error = False
    reset_error_type: str | None = None
    reset_status_code: int | None = None

    try:
        async with asyncio.timeout(DATA_SHARING_TIMEOUT_SECONDS):
            try:
                current = await get_code_assist_global_user_setting(
                    access_token,
                    session=http_session,
                    timeout_seconds=DATA_SHARING_CALL_TIMEOUT_SECONDS,
                )
            except CodeAssistError as exc:
                if exc.status_code != 404:
                    raise
                before = DATA_SHARING_UNKNOWN
                needs_disable = force or account.data_sharing_last_set_at is None
            else:
                before = parse_data_sharing_state(current)
                discovered_project = _extract_project_id(current)
                if before == DATA_SHARING_OFF:
                    after = DATA_SHARING_OFF
                elif before == DATA_SHARING_ON:
                    confirmed_on = True
                    needs_disable = True
                elif "freeTierDataCollectionOptin" not in current and (
                    force or account.data_sharing_last_set_at is None
                ):
                    needs_disable = True

            if needs_disable:
                project_id = (
                    discovered_project
                    or (account.workspace_id or "").strip()
                    or await resolve_code_assist_project(access_token, session=http_session)
                )
                attempted_disable = True
                try:
                    await set_code_assist_global_user_setting(
                        access_token,
                        project_id=project_id,
                        opt_in=False,
                        session=http_session,
                        timeout_seconds=DATA_SHARING_CALL_TIMEOUT_SECONDS,
                    )
                except CodeAssistError as exc:
                    had_error = True
                    reset_error_type = exc.__class__.__name__
                    reset_status_code = exc.status_code
                    if confirmed_on and exc.status_code not in (502, 504):
                        after = DATA_SHARING_ON
                    else:
                        after = DATA_SHARING_UNKNOWN
                else:
                    wrote_disable = True
                    readback = await get_code_assist_global_user_setting(
                        access_token,
                        session=http_session,
                        timeout_seconds=DATA_SHARING_CALL_TIMEOUT_SECONDS,
                    )
                    after = parse_data_sharing_state(readback)
    except Exception as exc:
        had_error = True
        reset_error_type = exc.__class__.__name__
        logger.warning(
            "Gemini data sharing recheck failed account_id=%s error_type=%s",
            account.id,
            reset_error_type,
        )
        after = DATA_SHARING_UNKNOWN

    await _persist_data_sharing(
        account.id,
        after,
        checked_at,
        last_set_at=checked_at if wrote_disable and not had_error else None,
        clear_last_set=had_error or after == DATA_SHARING_ON,
    )
    if confirmed_on and attempted_disable:
        if after == DATA_SHARING_OFF:
            await AuditService.log(
                "gemini_data_sharing_reset_off",
                details={"account_id": account.id, "before": DATA_SHARING_ON, "after": after},
            )
            logger.info(
                "Gemini data sharing was on and set off account_id=%s before=on after=off",
                account.id,
            )
        else:
            details: dict[str, str | int] = {"account_id": account.id, "before": DATA_SHARING_ON, "after": after}
            if reset_error_type is not None:
                details["error_type"] = reset_error_type
            if reset_status_code is not None:
                details["status_code"] = reset_status_code
            await AuditService.log("gemini_data_sharing_reset_failed", details=details)
            logger.warning(
                "Gemini data sharing reset did not confirm off account_id=%s before=on after=%s",
                account.id,
                after,
            )
    return DataSharingRecheckOutcome(
        before=before, after=after, changed=attempted_disable and after == DATA_SHARING_OFF
    )


def due_ids(accounts: list[Account], *, now: datetime | None = None) -> list[str]:
    settings = get_settings()
    current = now if now is not None else utcnow()
    return [
        account.id
        for account in accounts
        if normalize_provider_name(account.provider) == GEMINI_PROVIDER_NAME
        and account.status not in _SKIPPED_STATUSES
        and is_locally_owned(account, settings)
        and data_sharing_check_due(account, now=current)
    ]


async def run_due(
    account_ids: list[str],
    *,
    repo_factory: Callable[[], AbstractAsyncContextManager[Any]],
    auth_manager_factory: Callable[[Any], Any],
    encryptor: TokenEncryptor,
    now: Callable[[], datetime],
) -> None:
    settings = get_settings()
    for account_id in account_ids:
        try:
            async with repo_factory() as repo:
                account = await repo.get_by_id(account_id)
                if account is None or account.status in _SKIPPED_STATUSES or not is_locally_owned(account, settings):
                    continue
                manager = auth_manager_factory(repo)
                fresh = await manager.ensure_fresh(account, force=False)
                access_token = encryptor.decrypt(fresh.access_token_encrypted)
                snapshot = Account(
                    id=fresh.id,
                    provider=fresh.provider,
                    workspace_id=fresh.workspace_id,
                    data_sharing_state=fresh.data_sharing_state,
                    data_sharing_checked_at=fresh.data_sharing_checked_at,
                    data_sharing_last_set_at=fresh.data_sharing_last_set_at,
                )
            await recheck_gemini_data_sharing(snapshot, access_token, now=now(), force=False)
        except Exception as exc:
            logger.warning(
                "Gemini data sharing scheduled check failed account_id=%s error_type=%s",
                account_id,
                exc.__class__.__name__,
            )
            await _persist_data_sharing(account_id, DATA_SHARING_UNKNOWN, to_utc_naive(now()), clear_last_set=True)


async def _run_cli(*, enforce: bool) -> int:
    settings = get_settings()
    encryptor = TokenEncryptor()
    await init_http_client()
    counts = {DATA_SHARING_OFF: 0, DATA_SHARING_ON: 0, DATA_SHARING_UNKNOWN: 0}
    try:
        async with get_background_session() as session:
            repo = AccountsRepository(session)
            account_ids = [
                account.id
                for account in await repo.list_accounts()
                if normalize_provider_name(account.provider) == GEMINI_PROVIDER_NAME
                and is_locally_owned(account, settings)
                and account.status not in _SKIPPED_STATUSES
            ]
        for index, account_id in enumerate(account_ids, start=1):
            try:
                async with get_background_session() as session:
                    repo = AccountsRepository(session)
                    account = await repo.get_by_id(account_id)
                    if account is None:
                        continue
                    fresh = await AuthManager(repo).ensure_fresh(account, force=False)
                    access_token = encryptor.decrypt(fresh.access_token_encrypted)
                    snapshot = Account(
                        id=fresh.id,
                        provider=fresh.provider,
                        workspace_id=fresh.workspace_id,
                        data_sharing_state=fresh.data_sharing_state,
                        data_sharing_checked_at=fresh.data_sharing_checked_at,
                        data_sharing_last_set_at=fresh.data_sharing_last_set_at,
                    )
            except Exception as exc:
                counts[DATA_SHARING_UNKNOWN] += 1
                print(
                    f"Account {index}: Free-tier data sharing setting: unknown "
                    f"(auth refresh failed: {exc.__class__.__name__})"
                )
                continue
            if enforce:
                outcome = await recheck_gemini_data_sharing(snapshot, access_token, force=True)
                after = outcome.after if outcome is not None else DATA_SHARING_UNKNOWN
                before = outcome.before if outcome is not None else DATA_SHARING_UNKNOWN
                counts[after] = counts.get(after, 0) + 1
                print(f"Account {index}: Free-tier data sharing setting: {after} (before: {before})")
            else:
                try:
                    payload = await get_code_assist_global_user_setting(
                        access_token,
                        timeout_seconds=DATA_SHARING_CALL_TIMEOUT_SECONDS,
                    )
                    state = parse_data_sharing_state(payload)
                except Exception:
                    state = DATA_SHARING_UNKNOWN
                counts[state] = counts.get(state, 0) + 1
                print(f"Account {index}: Free-tier data sharing setting: {state}")
        print(
            f"Summary ({len(account_ids)} Gemini accounts): "
            f"off={counts[DATA_SHARING_OFF]} on={counts[DATA_SHARING_ON]} unknown={counts[DATA_SHARING_UNKNOWN]}"
        )
        if enforce and (counts[DATA_SHARING_ON] > 0 or counts[DATA_SHARING_UNKNOWN] > 0):
            return 1
        return 0
    finally:
        await close_http_client()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check or enforce the Gemini v1internal free-tier data sharing setting (freeTierDataCollectionOptin)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Read the current freeTierDataCollectionOptin state without changing it (omitted fields report as unknown).",
    )
    mode.add_argument(
        "--enforce",
        action="store_true",
        help="Write freeTierDataCollectionOptin=false for accounts where it is on or omitted.",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run_cli(enforce=bool(args.enforce)))


if __name__ == "__main__":
    raise SystemExit(main())
