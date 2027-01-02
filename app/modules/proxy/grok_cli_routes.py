from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from anyio import CancelScope
from fastapi import APIRouter, Request, Response, Security
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.auth.dependencies import validate_proxy_api_key
from app.core.errors import openai_error
from app.core.exceptions import ProxyModelNotAllowed
from app.core.model_aliases import model_is_visible
from app.core.providers import GROK_PROVIDER_NAME, normalize_provider_name
from app.core.providers.grok import canonical_grok_model, is_grok_model
from app.core.providers.grok_cli import GROK_CLI_PROVIDER_NAME, GROK_CLI_SEAT_XAI
from app.db.models import AccountStatus
from app.db.request_models import LimitType
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.grok_cli_gateway import GrokCliGateway, GrokCliGatewayError, GrokCliOpenedAttempt
from app.modules.proxy.grok_cli_support import GrokCliUsageTracker
from app.modules.proxy.request_admission import enforce_request_limits
from app.modules.proxy.reservations import effective_model_for_api_key, release_reservation
from app.modules.proxy.response_errors import logged_error_json_response

router = APIRouter(prefix="/grok-cli", tags=["grok-cli"])

_TAIL_BYTES = 128 * 1024
_ACTIVE_GROK_API_STATUSES = frozenset({AccountStatus.ACTIVE, AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED})
_ALLOWED_CURSOR_PASSTHROUGH_PATHS = frozenset(
    {
        "aiserver.v1.ChatService/StreamUnifiedChat",
        "aiserver.v1.ChatService/StreamUnifiedChatWithTools",
        "aiserver.v1.AiService/StreamChat",
        "agent.v1.AgentService/Run",
        "agent.v1.AgentService/RunSSE",
    }
)


def get_grok_cli_gateway(request: Request) -> GrokCliGateway:
    gateway = getattr(request.app.state, "grok_cli_gateway", None)
    if not isinstance(gateway, GrokCliGateway):
        gateway = GrokCliGateway()
        request.app.state.grok_cli_gateway = gateway
    return gateway


def grok_cli_model_allowed_for_api_key(api_key: ApiKeyData | None, model: str) -> bool:
    if not model_is_visible(model):
        return False
    if api_key is None:
        return True
    if api_key.enforced_model:
        enforced = canonical_grok_model(api_key.enforced_model)
        if enforced != canonical_grok_model(model):
            return False
    if not api_key.allowed_models:
        return True
    target = canonical_grok_model(model)
    for allowed in api_key.allowed_models:
        cleaned = allowed.strip().lower()
        if cleaned == "*":
            return True
        if cleaned == "grok-*" and is_grok_model(target):
            return True
        if is_grok_model(cleaned) and canonical_grok_model(cleaned) == target:
            return True
    return False


def _validate_grok_cli_model_access(api_key: ApiKeyData | None, model: str) -> None:
    if not grok_cli_model_allowed_for_api_key(api_key, model):
        raise ProxyModelNotAllowed(f"This API key does not have access to model '{model}'")


def _has_paid_grok_cost_limit(api_key: ApiKeyData | None, model: str) -> bool:
    if api_key is None or not api_key.limits:
        return False
    target = canonical_grok_model(model)
    for limit in api_key.limits:
        if limit.limit_type != LimitType.COST_USD:
            continue
        if limit.model_filter is None:
            return True
        if is_grok_model(limit.model_filter) and canonical_grok_model(limit.model_filter) == target:
            return True
    return False


async def _has_connected_grok_api_account() -> bool:
    async with get_background_session() as session:
        accounts = await AccountsRepository(session).list_accounts()
        return any(
            normalize_provider_name(account.provider) == GROK_PROVIDER_NAME
            and account.status in _ACTIVE_GROK_API_STATUSES
            for account in accounts
        )


async def should_route_grok_cli(
    request: Request,
    effective_model: str,
    api_key: ApiKeyData | None,
) -> bool:
    if not is_grok_model(effective_model):
        return False
    explicit = (request.headers.get("x-agent-lb-provider") or "").strip().lower()
    if explicit in {"grok", "grok-api"}:
        return False
    if _has_paid_grok_cost_limit(api_key, effective_model) and await _has_connected_grok_api_account():
        return False
    if explicit in {"grok_cli", "grok-cli"}:
        return True
    gateway = get_grok_cli_gateway(request)
    return await gateway.has_servable_accounts(api_key, seat_kind=GROK_CLI_SEAT_XAI)


def _stream_attempt_body(gateway: GrokCliGateway, attempt: GrokCliOpenedAttempt) -> AsyncIterator[bytes]:
    async def iterator() -> AsyncIterator[bytes]:
        tail = bytearray()
        tracker = GrokCliUsageTracker()
        failed = False
        cancelled = False
        try:
            async for chunk in attempt.response.content.iter_any():
                if not chunk:
                    continue
                tracker.feed(chunk)
                tail.extend(chunk)
                if len(tail) > _TAIL_BYTES:
                    del tail[:-_TAIL_BYTES]
                yield chunk
        except asyncio.CancelledError:
            cancelled = True
            raise
        except BaseException:
            failed = True
            raise
        finally:
            with CancelScope(shield=True):
                await gateway.finish(
                    attempt,
                    tail=bytes(tail),
                    failed=failed,
                    cancelled=cancelled,
                    observed_usage=tracker.finalize(),
                )

    return iterator()


def _error_response(request: Request, exc: GrokCliGatewayError) -> Response:
    error_type = {
        401: "authentication_error",
        403: "permission_error",
        429: "rate_limit_error",
    }.get(exc.status_code, "invalid_request_error" if exc.status_code < 500 else "server_error")
    return logged_error_json_response(
        request,
        exc.status_code,
        openai_error(exc.code, exc.message, error_type=error_type),
    )


async def proxy_grok_cli_http(
    request: Request,
    *,
    upstream_path: str,
    effective_model: str,
    raw_body: dict[str, Any],
    api_key: ApiKeyData | None,
) -> Response:
    _validate_grok_cli_model_access(api_key, effective_model)
    reservation = await enforce_request_limits(
        api_key,
        request_model=effective_model,
        request_service_tier=None,
        provider=GROK_CLI_PROVIDER_NAME,
    )
    body = dict(raw_body)
    body["model"] = effective_model
    encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
    gateway = get_grok_cli_gateway(request)
    try:
        attempt = await gateway.open_request(
            method="POST",
            path=upstream_path,
            raw_body=encoded,
            inbound_headers=request.headers,
            model=effective_model,
            api_key=api_key,
            parsed_body=body,
            cursor_passthrough=False,
            transport="grok-cli",
            reservation=reservation,
        )
    except GrokCliGatewayError as exc:
        await release_reservation(reservation)
        return _error_response(request, exc)
    except BaseException:
        with CancelScope(shield=True):
            await release_reservation(reservation)
        raise

    stream_requested = bool(body.get("stream")) or "text/event-stream" in attempt.media_type.lower()
    if stream_requested:
        return StreamingResponse(
            _stream_attempt_body(gateway, attempt),
            status_code=attempt.status_code,
            media_type=attempt.media_type,
            headers=attempt.headers,
        )
    try:
        content = await attempt.response.read()
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            await gateway.finish(attempt, tail=b"", failed=False, cancelled=True)
        raise
    except BaseException:
        with CancelScope(shield=True):
            await gateway.finish(attempt, tail=b"", failed=True)
        raise
    await gateway.finish(attempt, tail=content, failed=False)
    return Response(
        content=content,
        status_code=attempt.status_code,
        media_type=attempt.media_type,
        headers=attempt.headers,
    )


async def _parse_json_object(request: Request) -> tuple[dict[str, Any] | None, Response | None]:
    raw = await request.body()
    try:
        parsed = json.loads(raw or b"{}")
    except ValueError:
        return None, logged_error_json_response(
            request,
            400,
            openai_error("invalid_request_error", "Request body is not valid JSON.", error_type="invalid_request_error"),
        )
    if not isinstance(parsed, dict):
        return None, logged_error_json_response(
            request,
            400,
            openai_error(
                "invalid_request_error", "Request body must be a JSON object.", error_type="invalid_request_error"
            ),
        )
    return parsed, None


@router.get("/v1/models")
async def list_grok_cli_models(
    request: Request,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    gateway = get_grok_cli_gateway(request)
    models = await gateway.discover_models(api_key)
    created = int(time.time())
    data = [
        {
            "id": model_id,
            "object": "model",
            "created": created,
            "owned_by": GROK_CLI_PROVIDER_NAME,
        }
        for model_id in models
        if grok_cli_model_allowed_for_api_key(api_key, model_id)
    ]
    return JSONResponse({"object": "list", "data": data})


@router.get("/v1/models/{model_id:path}")
async def retrieve_grok_cli_model(
    request: Request,
    model_id: str,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    gateway = get_grok_cli_gateway(request)
    models = await gateway.discover_models(api_key)
    if model_id in models and grok_cli_model_allowed_for_api_key(api_key, model_id):
        return JSONResponse(
            {
                "id": model_id,
                "object": "model",
                "created": int(time.time()),
                "owned_by": GROK_CLI_PROVIDER_NAME,
            }
        )
    return JSONResponse(
        status_code=404,
        content=openai_error(
            "model_not_found",
            f"The model '{model_id}' does not exist or you do not have access to it.",
            error_type="invalid_request_error",
        ),
    )


@router.post("/v1/responses")
async def grok_cli_responses(
    request: Request,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    body, error = await _parse_json_object(request)
    if error is not None or body is None:
        assert error is not None
        return error
    raw_model = body.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        return logged_error_json_response(
            request,
            400,
            openai_error("invalid_request_error", "model is required", error_type="invalid_request_error"),
        )
    effective_model = effective_model_for_api_key(api_key, raw_model.strip())
    return await proxy_grok_cli_http(
        request,
        upstream_path="v1/responses",
        effective_model=effective_model,
        raw_body=body,
        api_key=api_key,
    )


@router.post("/v1/chat/completions")
async def grok_cli_chat_completions(
    request: Request,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    body, error = await _parse_json_object(request)
    if error is not None or body is None:
        assert error is not None
        return error
    raw_model = body.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        return logged_error_json_response(
            request,
            400,
            openai_error("invalid_request_error", "model is required", error_type="invalid_request_error"),
        )
    effective_model = effective_model_for_api_key(api_key, raw_model.strip())
    return await proxy_grok_cli_http(
        request,
        upstream_path="v1/chat/completions",
        effective_model=effective_model,
        raw_body=body,
        api_key=api_key,
    )


@router.post("/v1/messages")
async def grok_cli_messages(
    request: Request,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    body, error = await _parse_json_object(request)
    if error is not None or body is None:
        assert error is not None
        return error
    raw_model = body.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        return logged_error_json_response(
            request,
            400,
            openai_error("invalid_request_error", "model is required", error_type="invalid_request_error"),
        )
    effective_model = effective_model_for_api_key(api_key, raw_model.strip())
    return await proxy_grok_cli_http(
        request,
        upstream_path="v1/messages",
        effective_model=effective_model,
        raw_body=body,
        api_key=api_key,
    )


class _DuplicateJsonKeyError(ValueError):
    pass


def _strict_json_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(key)
        result[key] = value
    return result


_CURSOR_MODEL_KEYS = frozenset(
    {
        "model",
        "modelName",
        "model_name",
        "modelId",
        "model_id",
        "displayModelId",
        "display_model_id",
    }
)


def _collect_cursor_models(root: Any) -> list[Any]:
    found: list[Any] = []
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _CURSOR_MODEL_KEYS:
                    found.append(value)
                elif isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return found


@router.api_route("/cursor/{path:path}", methods=["POST"])
async def grok_cli_cursor_passthrough(
    request: Request,
    path: str,
    api_key: ApiKeyData | None = Security(validate_proxy_api_key),
) -> Response:
    normalized_path = path.lstrip("/")
    if normalized_path not in _ALLOWED_CURSOR_PASSTHROUGH_PATHS:
        return logged_error_json_response(
            request,
            403,
            openai_error(
                "cursor_path_not_allowed",
                "This Cursor RPC path is not permitted through the Grok CLI proxy.",
                error_type="permission_error",
            ),
        )
    raw = await request.body()
    parsed: dict[str, Any] | None = None
    duplicate_json_key = False
    try:
        candidate = json.loads(raw, object_pairs_hook=_strict_json_pairs_hook) if raw else None
        if isinstance(candidate, dict):
            parsed = candidate
    except _DuplicateJsonKeyError:
        duplicate_json_key = True
    except (ValueError, RecursionError):
        parsed = None

    raw_models = _collect_cursor_models(parsed) if parsed is not None else []
    has_model_restriction = api_key is not None and (bool(api_key.allowed_models) or bool(api_key.enforced_model))
    if has_model_restriction:
        if duplicate_json_key or parsed is None or not raw_models:
            raise ProxyModelNotAllowed(
                "Restricted API keys must send a valid JSON body with explicit allowed model fields for Cursor passthrough"
            )
        checked_models: list[str] = []
        for candidate_model in raw_models:
            if not isinstance(candidate_model, str) or not candidate_model.strip():
                raise ProxyModelNotAllowed("Invalid model field in Cursor passthrough payload")
            cleaned = candidate_model.strip()
            _validate_grok_cli_model_access(api_key, cleaned)
            checked_models.append(cleaned)
        effective_model = checked_models[0]
    else:
        first_str = next((m.strip() for m in raw_models if isinstance(m, str) and m.strip()), None)
        effective_model = first_str or "grok-4.7"
        _validate_grok_cli_model_access(api_key, effective_model)
    reservation = await enforce_request_limits(
        api_key,
        request_model=effective_model,
        request_service_tier=None,
        provider=GROK_CLI_PROVIDER_NAME,
    )
    gateway = get_grok_cli_gateway(request)
    try:
        attempt = await gateway.open_request(
            method=request.method,
            path=normalized_path,
            raw_body=raw,
            inbound_headers=request.headers,
            model=effective_model,
            api_key=api_key,
            parsed_body=parsed,
            cursor_passthrough=True,
            transport="grok-cli-cursor",
            reservation=reservation,
        )
    except GrokCliGatewayError as exc:
        await release_reservation(reservation)
        return _error_response(request, exc)
    except BaseException:
        with CancelScope(shield=True):
            await release_reservation(reservation)
        raise
    return StreamingResponse(
        _stream_attempt_body(gateway, attempt),
        status_code=attempt.status_code,
        media_type=attempt.media_type,
        headers=attempt.headers,
    )
