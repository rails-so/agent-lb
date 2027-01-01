from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Request, Response
from sqlalchemy import select

from app.core.audit.service import AuditService
from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.core.exceptions import DashboardBadRequestError, DashboardNotFoundError
from app.core.request_locality import resolve_request_client_host
from app.db.access_models import TeamMember
from app.dependencies import ApiKeysContext, get_api_keys_context
from app.modules.api_keys.schemas import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyResponse,
    ApiKeyTrendsResponse,
    ApiKeyUpdateRequest,
    ApiKeyUsage7DayResponse,
)
from app.modules.api_keys.service_data import (
    ApiKeyNotFoundError,
    ApiKeyValidationError,
    MemberKeyScopeRequiredError,
)

router = APIRouter(
    prefix="/api/api-keys",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


async def _member_name(member_id: str | None, context: ApiKeysContext) -> str | None:
    if member_id is None:
        return None
    return await context.session.scalar(select(TeamMember.name).where(TeamMember.id == member_id))


@router.post("/", response_model=ApiKeyCreateResponse)
async def create_api_key(
    request: Request,
    payload: ApiKeyCreateRequest = Body(...),
    context: ApiKeysContext = Depends(get_api_keys_context),
) -> ApiKeyCreateResponse:
    try:
        created = await context.service.create_key(payload)
    except ApiKeyValidationError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_api_key_payload") from exc
    AuditService.log_async(
        "api_key_created",
        actor_ip=resolve_request_client_host(request),
        details={"key_id": created.id},
    )
    member_name = await _member_name(created.member_id, context)
    return created.model_copy(update={"member_name": member_name}) if member_name is not None else created


@router.get("/", response_model=list[ApiKeyResponse])
async def list_api_keys(
    context: ApiKeysContext = Depends(get_api_keys_context),
) -> list[ApiKeyResponse]:
    rows = await context.service.list_keys()
    member_ids = {row.member_id for row in rows if row.member_id is not None}
    names: dict[str, str] = {}
    if member_ids:
        result = await context.session.execute(
            select(TeamMember.id, TeamMember.name).where(TeamMember.id.in_(member_ids))
        )
        names = {member_id: name for member_id, name in result.all()}
    return [
        row.model_copy(update={"member_name": names.get(row.member_id)}) if row.member_id is not None else row
        for row in rows
    ]


@router.patch("/{key_id}", response_model=ApiKeyResponse)
async def update_api_key(
    request: Request,
    key_id: str,
    payload: ApiKeyUpdateRequest = Body(...),
    context: ApiKeysContext = Depends(get_api_keys_context),
) -> ApiKeyResponse:
    try:
        row = await context.service.update_key(key_id, payload)
    except ApiKeyNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc
    except MemberKeyScopeRequiredError as exc:
        raise DashboardBadRequestError(str(exc), code="member_key_scope_required") from exc
    except ApiKeyValidationError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_api_key_payload") from exc
    if "is_active" in payload.model_fields_set and payload.is_active is False and row.is_active is False:
        AuditService.log_async(
            "api_key_revoked",
            actor_ip=resolve_request_client_host(request),
            details={"key_id": row.id},
        )
    member_name = await _member_name(row.member_id, context)
    return row.model_copy(update={"member_name": member_name}) if member_name is not None else row


@router.delete("/{key_id}")
async def delete_api_key(
    request: Request,
    key_id: str,
    context: ApiKeysContext = Depends(get_api_keys_context),
) -> Response:
    try:
        await context.service.delete_key(key_id)
    except ApiKeyNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc
    AuditService.log_async(
        "api_key_revoked",
        actor_ip=resolve_request_client_host(request),
        details={"key_id": key_id},
    )
    return Response(status_code=204)


@router.post("/{key_id}/regenerate", response_model=ApiKeyCreateResponse)
async def regenerate_api_key(
    key_id: str,
    context: ApiKeysContext = Depends(get_api_keys_context),
) -> ApiKeyCreateResponse:
    try:
        row = await context.service.regenerate_key(key_id)
    except ApiKeyNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc
    member_name = await _member_name(row.member_id, context)
    return row.model_copy(update={"member_name": member_name}) if member_name is not None else row


@router.get("/{key_id}/trends", response_model=ApiKeyTrendsResponse)
async def get_api_key_trends(
    key_id: str,
    context: ApiKeysContext = Depends(get_api_keys_context),
) -> ApiKeyTrendsResponse:
    result = await context.service.get_key_trends(key_id)
    if result is None:
        raise DashboardNotFoundError(f"API key not found: {key_id}")
    return result


@router.get("/{key_id}/usage-7d", response_model=ApiKeyUsage7DayResponse)
async def get_api_key_usage_7d(
    key_id: str,
    context: ApiKeysContext = Depends(get_api_keys_context),
) -> ApiKeyUsage7DayResponse:
    result = await context.service.get_key_usage_7d(key_id)
    if result is None:
        raise DashboardNotFoundError(f"API key not found: {key_id}")
    return result
