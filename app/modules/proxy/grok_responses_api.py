from __future__ import annotations

from collections.abc import AsyncIterator

from anyio import CancelScope
from fastapi import Request, Response
from fastapi.responses import StreamingResponse

from app.core.anthropic.models import AnthropicMessageRequest
from app.core.providers.grok_body import GrokResponsesBody, validate_grok_request_body
from app.dependencies import get_anthropic_proxy_context
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.anthropic_proxy_error import AnthropicProxyError
from app.modules.proxy.openrouter_api import _prime_stream


async def grok_responses_response(
    request: Request,
    effective_model: str,
    raw_body: dict,
    api_key: ApiKeyData | None,
) -> Response:
    from app.core.errors import openai_error
    from app.modules.proxy.anthropic_errors import collect_anthropic_body, estimate_anthropic_request_usage
    from app.modules.proxy.request_admission import enforce_request_limits
    from app.modules.proxy.request_policy import validate_model_access
    from app.modules.proxy.reservations import release_reservation
    from app.modules.proxy.response_errors import logged_error_json_response

    validate_model_access(api_key, effective_model)
    body = GrokResponsesBody(raw_body)
    body["model"] = effective_model
    validation_error = validate_grok_request_body(body)
    if validation_error is not None:
        return logged_error_json_response(
            request,
            400,
            openai_error(
                "invalid_request_error",
                validation_error,
                error_type="invalid_request_error",
            ),
        )
    stream_requested = bool(body.get("stream", False))
    routing_payload = AnthropicMessageRequest(
        model=effective_model,
        max_tokens=body.get("max_output_tokens") or 4096,
        messages=[{"role": "user", "content": ""}],
        stream=stream_requested,
    )
    reservation = await enforce_request_limits(
        api_key,
        request_model=effective_model,
        request_service_tier=None,
        request_usage_budget=estimate_anthropic_request_usage(routing_payload, raw_body=await request.body()),
    )

    async def release_body(stream_iter: AsyncIterator[bytes], first: bytes) -> AsyncIterator[bytes]:
        try:
            yield first
            async for chunk in stream_iter:
                yield chunk
        finally:
            with CancelScope(shield=True):
                await release_reservation(reservation)

    try:
        stream = await get_anthropic_proxy_context(request).service.stream_messages(
            routing_payload,
            request.headers,
            openai_body=body,
            api_key=api_key,
            api_key_reservation=reservation,
        )
        if stream_requested:
            try:
                first = await _prime_stream(request, stream.body)
                if first is None:
                    await release_reservation(reservation)
                    return Response(status_code=499)
            except StopAsyncIteration:
                await release_reservation(reservation)
                return Response(content=b"", media_type=stream.media_type)
            return StreamingResponse(release_body(stream.body, first), media_type=stream.media_type)
        try:
            return Response(content=await collect_anthropic_body(stream.body), media_type=stream.media_type)
        finally:
            await release_reservation(reservation)
    except AnthropicProxyError as exc:
        await release_reservation(reservation)
        return logged_error_json_response(
            request,
            exc.status_code,
            openai_error(
                exc.code,
                exc.message,
                error_type={401: "authentication_error", 403: "permission_error", 429: "rate_limit_error"}.get(
                    exc.status_code, "invalid_request_error" if exc.status_code < 500 else "server_error"
                ),
            ),
        )
    except BaseException:
        with CancelScope(shield=True):
            await release_reservation(reservation)
        raise
