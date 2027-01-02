from __future__ import annotations

import hmac
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, SecretStr

from app.core.audit.service import AuditService
from app.core.auth import generate_unique_account_id
from app.core.auth.dependencies import validate_dashboard_session
from app.core.crypto import TokenEncryptor
from app.core.exceptions import DashboardBadRequestError, DashboardConflictError
from app.core.providers.grok_cli import (
    GROK_CLI_DEFAULT_PLAN,
    GROK_CLI_PROVIDER_NAME,
    GROK_CLI_SEAT_CURSOR,
    GROK_CLI_SEAT_XAI,
    GROK_CLI_VALID_SEAT_KINDS,
    is_trusted_grok_cli_origin,
)
from app.core.request_locality import resolve_request_client_host
from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import Account, AccountStatus
from app.dependencies import AccountsContext, get_accounts_context
from app.modules.accounts.identity_repository import AccountIdentityConflictError
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.schemas import AccountImportResponse
from app.modules.pools.seat_quota import parse_seat_timestamp
from app.modules.proxy.account_cache import get_account_selection_cache

router = APIRouter(
    prefix="/api/accounts",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session)],
)


class GrokCliSeatImportRequest(BaseModel):
    access_token: SecretStr | None = Field(default=None, alias="accessToken")
    refresh_token: SecretStr | None = Field(default=None, alias="refreshToken")
    seat_kind: str = Field(default=GROK_CLI_SEAT_XAI, alias="seatKind")
    api_origin: str | None = Field(default=None, alias="apiOrigin")
    email: str | None = None
    alias: str | None = None
    account_id: str | None = Field(default=None, alias="accountId")
    expires_at: str | None = Field(default=None, alias="expiresAt")
    auth_json: dict[str, Any] | None = Field(default=None, alias="authJson")

    model_config = {"populate_by_name": True}


class GrokCliSeatImportBatchResponse(BaseModel):
    imported: list[AccountImportResponse]


def _default_identity(token: str, seat_kind: str) -> tuple[str, str]:
    tag = sha256(token.encode("utf-8")).hexdigest()[:8]
    return f"grok-cli+{seat_kind}-{tag}@grok.local", f"grok_cli_{seat_kind}_{tag}"


def _parse_expires_at(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw) / 1000.0 if float(raw) > 1e12 else float(raw)
        return to_utc_naive(datetime.fromtimestamp(ts, tz=timezone.utc))
    if isinstance(raw, str) and raw.strip():
        parsed = parse_seat_timestamp(raw.strip())
        return to_utc_naive(parsed) if parsed is not None else None
    return None


def _extract_entries_from_auth_json(document: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    cursor_entry = document.get("cursor::session")
    if isinstance(cursor_entry, dict) and cursor_entry.get("auth_mode") != "api_key":
        token = str(cursor_entry.get("key") or cursor_entry.get("access_token") or "").strip()
        if token:
            entries.append(
                {
                    "access_token": token,
                    "refresh_token": str(cursor_entry.get("refresh_token") or "").strip() or None,
                    "seat_kind": GROK_CLI_SEAT_CURSOR,
                    "api_origin": str(cursor_entry.get("api_origin") or "").strip() or None,
                    "email": str(cursor_entry.get("email") or "").strip() or None,
                    "account_id": str(cursor_entry.get("user_id") or "").strip() or None,
                    "expires_at": cursor_entry.get("expires_at"),
                }
            )
    for key_name, entry in document.items():
        if key_name == "cursor::session" or not isinstance(entry, dict) or entry.get("auth_mode") == "api_key":
            continue
        token = str(entry.get("key") or entry.get("access_token") or "").strip()
        if not token:
            continue
        issuer = str(entry.get("oidc_issuer") or "").strip()
        key_prefix = str(key_name).split("::", 1)[0].strip()
        origin = str(entry.get("api_origin") or "").strip() or None
        if origin is None and is_trusted_grok_cli_origin(key_prefix, GROK_CLI_SEAT_XAI):
            origin = key_prefix
        if not (
            is_trusted_grok_cli_origin(issuer, GROK_CLI_SEAT_XAI)
            or is_trusted_grok_cli_origin(key_prefix, GROK_CLI_SEAT_XAI)
        ):
            continue
        entries.append(
            {
                "access_token": token,
                "refresh_token": str(entry.get("refresh_token") or "").strip() or None,
                "seat_kind": GROK_CLI_SEAT_XAI,
                "api_origin": origin,
                "email": str(entry.get("email") or "").strip() or None,
                "account_id": str(entry.get("user_id") or "").strip() or None,
                "expires_at": entry.get("expires_at"),
            }
        )
    return entries


async def import_grok_cli_seats(
    repo: AccountsRepository,
    payload: GrokCliSeatImportRequest,
) -> GrokCliSeatImportBatchResponse:
    entries: list[dict[str, Any]] = []
    if payload.auth_json is not None:
        entries = _extract_entries_from_auth_json(payload.auth_json)
        if not entries:
            raise ValueError("No supported Grok CLI seat credentials found in authJson")
    else:
        token = payload.access_token.get_secret_value().strip() if payload.access_token is not None else ""
        if not token:
            raise ValueError("accessToken or authJson is required")
        seat_kind = payload.seat_kind.strip().lower()
        if seat_kind not in GROK_CLI_VALID_SEAT_KINDS:
            raise ValueError(f"Unsupported Grok CLI seatKind: {payload.seat_kind}")
        entries = [
            {
                "access_token": token,
                "refresh_token": payload.refresh_token.get_secret_value().strip() if payload.refresh_token else None,
                "seat_kind": seat_kind,
                "api_origin": (payload.api_origin or "").strip() or None,
                "email": (payload.email or "").strip() or None,
                "account_id": (payload.account_id or "").strip() or None,
                "expires_at": payload.expires_at,
                "alias": payload.alias,
            }
        ]

    encryptor = TokenEncryptor()
    existing_accounts = [
        acc for acc in await repo.list_accounts() if acc.provider == GROK_CLI_PROVIDER_NAME
    ]
    results: list[AccountImportResponse] = []
    for entry in entries:
        token = entry["access_token"]
        refresh = entry["refresh_token"] or token
        seat_kind = entry["seat_kind"]
        api_origin = entry.get("api_origin")
        if api_origin is not None and not is_trusted_grok_cli_origin(api_origin, seat_kind):
            raise ValueError("apiOrigin must be a trusted HTTPS domain for the selected Grok CLI seat kind")
        default_email, default_account_id = _default_identity(token, seat_kind)
        email = (entry.get("email") or default_email).strip().lower()
        raw_account_id = (entry.get("account_id") or default_account_id).strip()
        account_id = generate_unique_account_id(raw_account_id, email)
        for existing in existing_accounts:
            if hmac.compare_digest(encryptor.decrypt(existing.access_token_encrypted), token):
                account_id = existing.id
                raw_account_id = existing.chatgpt_account_id
                email = existing.email
                break
        account = Account(
            id=account_id,
            provider=GROK_CLI_PROVIDER_NAME,
            chatgpt_account_id=raw_account_id,
            email=email,
            workspace_id=None,
            workspace_label=api_origin,
            seat_type=seat_kind,
            plan_type=GROK_CLI_DEFAULT_PLAN,
            access_token_encrypted=encryptor.encrypt(token),
            refresh_token_encrypted=encryptor.encrypt(refresh),
            id_token_encrypted=None,
            last_refresh=utcnow(),
            access_expires_at=_parse_expires_at(entry.get("expires_at")),
            status=AccountStatus.ACTIVE,
            deactivation_reason=None,
        )
        saved = await repo.upsert_account_slot(account, preserve_unknown_workspace_duplicates=False)
        alias = entry.get("alias") or f"Grok CLI ({seat_kind})"
        if isinstance(alias, str) and alias.strip():
            await repo.update_alias(saved.id, alias.strip())
            saved.alias = alias.strip()
        results.append(
            AccountImportResponse(
                account_id=saved.id,
                email=saved.email,
                workspace_id=saved.workspace_id,
                workspace_label=saved.workspace_label,
                seat_type=saved.seat_type,
                plan_type=saved.plan_type,
                status=saved.status,
            )
        )
    get_account_selection_cache().invalidate()
    return GrokCliSeatImportBatchResponse(imported=results)


@router.post("/import/grok-cli", response_model=GrokCliSeatImportBatchResponse)
async def import_grok_cli_account(
    request: Request,
    context: AccountsContext = Depends(get_accounts_context),
) -> GrokCliSeatImportBatchResponse:
    try:
        raw_payload = await request.json()
        parsed = GrokCliSeatImportRequest.model_validate(raw_payload)
        response = await import_grok_cli_seats(context.repository, parsed)
    except ValueError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_grok_cli_seat") from exc
    except AccountIdentityConflictError as exc:
        raise DashboardConflictError(str(exc), code="duplicate_identity_conflict") from exc
    for imported in response.imported:
        AuditService.log_async(
            "account_created",
            actor_ip=resolve_request_client_host(request),
            details={"account_id": imported.account_id, "provider": GROK_CLI_PROVIDER_NAME},
        )
    return response
