from __future__ import annotations

import ipaddress
import os
import socket

from fastapi import APIRouter, Body, Depends, Request

from app.core.audit.service import AuditService
from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.core.config.settings_cache import get_settings_cache
from app.core.exceptions import DashboardBadRequestError
from app.core.request_locality import resolve_request_client_host
from app.core.upstream_proxy import invalidate_upstream_route_cache
from app.dependencies import SettingsContext, get_settings_context
from app.modules.accounts.service_caches import invalidate_additional_quotas_cache
from app.modules.settings.schemas import (
    MUTABLE_SETTINGS_FIELDS,
    DashboardSettingsResponse,
    DashboardSettingsUpdateRequest,
    RuntimeConnectAddressResponse,
)
from app.modules.settings.upstream_proxy_api import router as upstream_proxy_router
from app.modules.settings.upstream_proxy_api import validate_proxy_pool_id

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def _is_non_loopback_ipv4(value: str | None) -> bool:
    if not value:
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return isinstance(address, ipaddress.IPv4Address) and not address.is_loopback and not address.is_unspecified


def _resolve_hostname_ipv4(hostname: str) -> str | None:
    try:
        infos = socket.getaddrinfo(hostname, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError:
        return None
    for info in infos:
        candidate = info[4][0]
        if not isinstance(candidate, str):
            continue
        if _is_non_loopback_ipv4(candidate):
            return candidate
    return None


def _resolve_runtime_connect_address(request: Request) -> str:
    override = os.getenv("AGENT_LB_CONNECT_ADDRESS", "").strip()
    if override:
        return override

    request_host = request.url.hostname or ""
    if _is_non_loopback_ipv4(request_host):
        return request_host

    normalized_host = request_host.strip().lower()
    if normalized_host and normalized_host not in LOOPBACK_HOSTS:
        resolved_host = _resolve_hostname_ipv4(request_host)
        if resolved_host:
            return resolved_host
        return request_host
    return "<agent-lb-ip-or-dns>"


router = APIRouter(
    prefix="/api/settings",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


@router.get("", response_model=DashboardSettingsResponse)
async def get_settings(
    context: SettingsContext = Depends(get_settings_context),
) -> DashboardSettingsResponse:
    return await context.service.get_settings()


@router.get("/runtime/connect-address", response_model=RuntimeConnectAddressResponse)
async def get_runtime_connect_address(request: Request) -> RuntimeConnectAddressResponse:
    return RuntimeConnectAddressResponse(connect_address=_resolve_runtime_connect_address(request))


@router.put("", response_model=DashboardSettingsResponse)
async def update_settings(
    request: Request,
    payload: DashboardSettingsUpdateRequest = Body(...),
    context: SettingsContext = Depends(get_settings_context),
) -> DashboardSettingsResponse:
    current = await context.service.get_settings()
    provided = payload.model_dump(exclude_unset=True)
    pool_id = provided.get("upstream_proxy_default_pool_id")
    if "upstream_proxy_default_pool_id" in provided and pool_id is not None:
        await validate_proxy_pool_id(context, pool_id)
    try:
        updated = await context.service.update_settings(payload)
    except ValueError as exc:
        raise DashboardBadRequestError(str(exc), code="invalid_totp_config") from exc

    await get_settings_cache().invalidate()
    invalidate_upstream_route_cache()
    changed_fields = [
        field_name
        for field_name in MUTABLE_SETTINGS_FIELDS
        if getattr(current, field_name) != getattr(updated, field_name)
    ]
    if "additional_quota_routing_policies" in changed_fields:
        invalidate_additional_quotas_cache()
    AuditService.log_async(
        "settings_changed",
        actor_ip=resolve_request_client_host(request),
        details={"changed_fields": changed_fields},
    )
    return updated


router.include_router(upstream_proxy_router)
