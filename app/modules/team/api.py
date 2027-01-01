from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query, Request, Response

from app.core.audit.service import AuditService
from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.core.config.settings_cache import get_settings_cache
from app.core.exceptions import DashboardBadRequestError, DashboardNotFoundError
from app.core.request_locality import resolve_request_client_host
from app.dependencies import TeamContext, get_team_context
from app.modules.api_keys.api import _to_response as _api_key_to_response
from app.modules.api_keys.schemas import ApiKeyCreateResponse
from app.modules.api_keys.service_data import ApiKeyCreateData, ApiKeyValidationError, MemberKeyScopeRequiredError
from app.modules.team.schemas import (
    TeamMemberCreateRequest,
    TeamMemberKeyCreateRequest,
    TeamMemberResponse,
    TeamMemberUpdateRequest,
    TeamMemberUsageResponse,
    TeamOnboardingResponse,
    TeamOnboardingSnippets,
)
from app.modules.team.service import (
    TeamMemberNotFoundError,
    TeamValidationError,
    bump_api_key_cache_namespace,
    invalidate_team_member_caches,
)

router = APIRouter(
    prefix="/api/team",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


@router.get("/members", response_model=list[TeamMemberResponse])
async def list_team_members(
    context: TeamContext = Depends(get_team_context),
) -> list[TeamMemberResponse]:
    return await context.service.list_members()


@router.post("/members", response_model=TeamMemberResponse)
async def create_team_member(
    request: Request,
    payload: TeamMemberCreateRequest = Body(...),
    context: TeamContext = Depends(get_team_context),
) -> TeamMemberResponse:
    try:
        member = await context.service.create_member(payload)
    except TeamValidationError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_team_member_payload") from exc
    AuditService.log_async(
        "team_member_created",
        actor_ip=resolve_request_client_host(request),
        details={"member_id": member.id},
    )
    return member


@router.patch("/members/{member_id}", response_model=TeamMemberResponse)
async def update_team_member(
    request: Request,
    member_id: str,
    payload: TeamMemberUpdateRequest = Body(...),
    context: TeamContext = Depends(get_team_context),
) -> TeamMemberResponse:
    try:
        member = await context.service.update_member(member_id, payload)
    except TeamMemberNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc
    except TeamValidationError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_team_member_payload") from exc
    AuditService.log_async(
        "team_member_updated",
        actor_ip=resolve_request_client_host(request),
        details={"member_id": member.id, "changed_fields": sorted(payload.model_fields_set)},
    )
    return member


@router.delete("/members/{member_id}")
async def delete_team_member(
    request: Request,
    member_id: str,
    context: TeamContext = Depends(get_team_context),
) -> Response:
    try:
        await context.service.delete_member(member_id)
    except TeamMemberNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc
    AuditService.log_async(
        "team_member_deleted",
        actor_ip=resolve_request_client_host(request),
        details={"member_id": member_id},
    )
    return Response(status_code=204)


@router.post("/members/{member_id}/keys", response_model=ApiKeyCreateResponse)
async def create_team_member_key(
    request: Request,
    member_id: str,
    payload: TeamMemberKeyCreateRequest = Body(default=TeamMemberKeyCreateRequest()),
    context: TeamContext = Depends(get_team_context),
) -> ApiKeyCreateResponse:
    try:
        member = await context.service.get_member(member_id)
    except TeamMemberNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc

    try:
        created = await context.api_keys_service.create_key(
            ApiKeyCreateData(
                name=payload.name or member.name,
                allowed_models=None,
                expires_at=payload.expires_at,
                member_id=member.id,
                assigned_account_ids=payload.assigned_account_ids,
            )
        )
    except MemberKeyScopeRequiredError as exc:
        raise DashboardBadRequestError(str(exc), code="member_key_scope_required") from exc
    except ApiKeyValidationError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_api_key_payload") from exc

    invalidate_team_member_caches()
    await bump_api_key_cache_namespace()
    AuditService.log_async(
        "team_member_key_created",
        actor_ip=resolve_request_client_host(request),
        details={
            "member_id": member.id,
            "key_id": created.id,
            "assigned_account_count": len(created.assigned_account_ids),
        },
    )
    response = _api_key_to_response(created)
    return ApiKeyCreateResponse(**response.model_dump(), key=created.key)


@router.get("/members/{member_id}/usage", response_model=TeamMemberUsageResponse)
async def get_team_member_usage(
    member_id: str,
    window: str = Query(default="day", pattern=r"^(day|week|month)$"),
    context: TeamContext = Depends(get_team_context),
) -> TeamMemberUsageResponse:
    try:
        return await context.service.get_member_usage(member_id, window)
    except TeamMemberNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc
    except TeamValidationError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_team_window") from exc


@router.get("/members/{member_id}/onboarding", response_model=TeamOnboardingResponse)
async def get_team_member_onboarding(
    request: Request,
    member_id: str,
    context: TeamContext = Depends(get_team_context),
) -> TeamOnboardingResponse:
    try:
        await context.service.get_member(member_id)
    except TeamMemberNotFoundError as exc:
        raise DashboardNotFoundError(str(exc)) from exc

    settings = await get_settings_cache().get()
    configured = (getattr(settings, "team_public_base_url", None) or "").strip()
    base_url = configured.rstrip("/") if configured else str(request.base_url).rstrip("/")
    return TeamOnboardingResponse(base_url=base_url, snippets=_build_snippets(base_url))


def _build_snippets(base_url: str) -> TeamOnboardingSnippets:
    openai_base_url = f"{base_url}/v1"
    powershell_base_url = "'" + base_url.replace("'", "''") + "'"
    powershell_openai_url = "'" + openai_base_url.replace("'", "''") + "'"
    zsh_base_url = "'" + base_url.replace("'", "'\"'\"'") + "'"
    zsh_openai_url = "'" + openai_base_url.replace("'", "'\"'\"'") + "'"
    windows_powershell = "\n".join(
        (
            "# Claude Code",
            f"$env:ANTHROPIC_BASE_URL = {powershell_base_url}",
            '$env:ANTHROPIC_AUTH_TOKEN = "<key>"',
            "",
            "# Codex",
            f"$env:OPENAI_BASE_URL = {powershell_openai_url}",
            '$env:OPENAI_API_KEY = "<key>"',
        )
    )
    macos_zsh = "\n".join(
        (
            "# Claude Code",
            f"export ANTHROPIC_BASE_URL={zsh_base_url}",
            'export ANTHROPIC_AUTH_TOKEN="<key>"',
            "",
            "# Codex",
            f"export OPENAI_BASE_URL={zsh_openai_url}",
            'export OPENAI_API_KEY="<key>"',
        )
    )
    return TeamOnboardingSnippets(windows_powershell=windows_powershell, macos_zsh=macos_zsh)
