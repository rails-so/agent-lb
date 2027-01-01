from __future__ import annotations

from hashlib import sha256
from ipaddress import ip_address

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text

from app.core.config.settings import get_settings
from app.core.config.settings_cache import get_settings_cache
from app.core.request_locality import is_trusted_client
from app.db.pool_depth import pool_depth
from app.db.session import get_session
from app.modules.health.schemas import BridgeRingInfo, HealthCheckResponse, HealthResponse

router = APIRouter(tags=["health"])


def _is_internal_client_host(client_host: str | None) -> bool:
    if client_host in {"localhost"}:
        return True
    if client_host is None:
        return False
    try:
        address = ip_address(client_host)
    except ValueError:
        return False
    return address.is_loopback


@router.api_route("/health", methods=["GET", "HEAD"], response_model=HealthResponse)
@router.api_route("/api/health", methods=["GET", "HEAD"], response_model=HealthResponse)
@router.api_route("/api/hello", methods=["GET", "HEAD"], response_model=HealthResponse)
async def health_check() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/health/live", response_model=HealthCheckResponse)
async def health_live() -> HealthCheckResponse:
    return HealthCheckResponse(status="ok")


@router.get("/health/db-pool")
async def health_db_pool() -> dict:
    return pool_depth()


@router.get("/health/ready", response_model=HealthCheckResponse)
async def health_ready() -> HealthCheckResponse:
    draining = False
    try:
        import app.core.draining as draining_module

        draining = getattr(draining_module, "_draining", False)
    except (ImportError, AttributeError):
        pass

    if draining:
        raise HTTPException(status_code=503, detail="Service is draining")

    try:
        async for session in get_session():
            try:
                await session.execute(text("SELECT 1"))
                checks = {"database": "ok"}
                status = "ok"

                bridge_ring = _get_bridge_ring_info()
                failure_detail = _bridge_readiness_failure_detail()
                if failure_detail is not None:
                    raise HTTPException(status_code=503, detail=failure_detail)

                return HealthCheckResponse(status=status, checks=checks, bridge_ring=bridge_ring)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(
                    status_code=503,
                    detail="Service unavailable",
                )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Service unavailable",
        )

    raise HTTPException(status_code=503, detail="Service unavailable")


async def _require_trusted_drain_client(request: Request) -> None:

    settings = await get_settings_cache().get()
    if getattr(settings, "team_mode_enabled", False) and not is_trusted_client(request):
        raise HTTPException(status_code=403, detail="Internal access required")


@router.get("/internal/drain/status", include_in_schema=False)
async def internal_drain_status(request: Request) -> HealthCheckResponse:
    client_host = request.client.host if request.client is not None else None
    if not _is_internal_client_host(client_host):
        raise HTTPException(status_code=403, detail="Internal access required")

    import app.core.shutdown as shutdown_state

    return HealthCheckResponse(
        status="ok",
        checks={
            "draining": str(shutdown_state.is_draining()).lower(),
            "bridge_drain_active": str(shutdown_state.is_bridge_drain_active()).lower(),
            "in_flight": str(shutdown_state.get_in_flight()),
            "websockets": str(shutdown_state.get_websockets()),
            "answering_websockets": str(shutdown_state.get_answering_websockets()),
            "token_exchanges": str(shutdown_state.get_exchanges()),
        },
    )


@router.get("/internal/oauth/pending", include_in_schema=False)
async def internal_oauth_pending(request: Request) -> dict[str, object]:

    client_host = request.client.host if request.client is not None else None
    if not _is_internal_client_host(client_host):
        raise HTTPException(status_code=403, detail="Internal access required")
    await _require_trusted_drain_client(request)

    from app.modules.oauth.service import pending_oauth_flow_ages

    ages = await pending_oauth_flow_ages()
    return {"pending": len(ages), "ages_seconds": ages}


def _bridge_readiness_failure_detail() -> str | None:
    import app.core.startup as startup_module

    settings = get_settings()
    if not getattr(settings, "http_responses_session_bridge_enabled", True):
        return None
    if not startup_module._bridge_durable_schema_ready:
        return "Service bridge durable schema is not ready"
    return None


def _get_bridge_ring_info() -> BridgeRingInfo:
    settings = get_settings()
    instance_id = getattr(settings, "http_responses_session_bridge_instance_id", None)
    fingerprint = sha256((instance_id or "").encode()).hexdigest()
    return BridgeRingInfo(
        ring_fingerprint=fingerprint,
        ring_size=1,
        instance_id=instance_id,
        is_member=True,
    )


@router.get("/health/startup", response_model=HealthCheckResponse)
async def health_startup() -> HealthCheckResponse:
    import app.core.startup as startup_module

    if startup_module.startup_complete:
        return HealthCheckResponse(status="ok")
    raise HTTPException(status_code=503, detail="Service is starting")
