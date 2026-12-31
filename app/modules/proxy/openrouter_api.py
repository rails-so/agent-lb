from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator

from anyio import CancelScope
from fastapi import Request, Response
from fastapi.responses import StreamingResponse

from app.core.anthropic.models import AnthropicMessageRequest
from app.dependencies import get_anthropic_proxy_context
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.anthropic_proxy_error import AnthropicProxyError


async def _prime_stream(request: Request, body: AsyncIterator[bytes]) -> bytes | None:
    async def wait_for_disconnect() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    first = asyncio.ensure_future(anext(body))
    disconnected = asyncio.create_task(wait_for_disconnect())
    primed = False
    try:
        await asyncio.wait((first, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if disconnected.done():
            disconnected.result()
            return None
        chunk = first.result()
        primed = True
        return chunk
    finally:
        first.cancel()
        disconnected.cancel()
        with CancelScope(shield=True):
            await asyncio.gather(first, disconnected, return_exceptions=True)
            if not primed and isinstance(body, AsyncGenerator):
                await body.aclose()


async def chat_response(
    request: Request, effective_model: str, stream_requested: bool | None, api_key: ApiKeyData | None
) -> Response:
    from app.core.errors import openai_error
    from app.core.providers.grok import is_grok_model
    from app.core.providers.grok_body import validate_grok_request_body
    from app.core.providers.grok_budget import build_grok_request_budget
    from app.modules.proxy.anthropic_errors import collect_anthropic_body, estimate_anthropic_request_usage
    from app.modules.proxy.request_admission import enforce_request_limits
    from app.modules.proxy.request_policy import validate_model_access
    from app.modules.proxy.reservations import (
        forfeit_reservation,
        release_reservation,
        settle_grok_proxy_error_reservation,
    )
    from app.modules.proxy.response_errors import logged_error_json_response

    validate_model_access(api_key, effective_model)
    raw_body = await request.json()
    raw_body["model"] = effective_model
    grok_request = is_grok_model(effective_model)
    grok_budget = None
    if grok_request:
        validation_error = validate_grok_request_body(raw_body)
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
        grok_budget = build_grok_request_budget(
            effective_model,
            raw_body,
            output_limit_fields=("max_completion_tokens", "max_tokens"),
        )
    if stream_requested:
        raw_body["stream_options"] = {**(raw_body.get("stream_options") or {}), "include_usage": True}
    routing_payload = AnthropicMessageRequest(
        model=effective_model,
        max_tokens=raw_body.get("max_completion_tokens") or raw_body.get("max_tokens") or 4096,
        messages=[{"role": "user", "content": ""}],
        stream=stream_requested,
    )
    reservation = await enforce_request_limits(
        api_key,
        request_model=effective_model,
        request_service_tier=None,
        request_usage_budget=estimate_anthropic_request_usage(routing_payload, raw_body=await request.body()),
        grok_budget=grok_budget,
    )
    if (
        grok_request
        and raw_body.get("max_completion_tokens") is None
        and raw_body.get("max_tokens") is None
        and reservation is not None
        and reservation.effective_output_tokens is not None
    ):
        raw_body["max_completion_tokens"] = reservation.effective_output_tokens
        routing_payload = routing_payload.model_copy(update={"max_tokens": reservation.effective_output_tokens})

    dispose_reservation = forfeit_reservation if grok_request else release_reservation

    async def release_body(body: AsyncIterator[bytes], first: bytes) -> AsyncIterator[bytes]:
        try:
            yield first
            async for chunk in body:
                yield chunk
        finally:
            with CancelScope(shield=True):
                await dispose_reservation(reservation)

    try:
        stream = await get_anthropic_proxy_context(request).service.stream_messages(
            routing_payload,
            request.headers,
            openai_body=raw_body,
            api_key=api_key,
            api_key_reservation=reservation,
        )
        if stream_requested:
            try:
                first = await _prime_stream(request, stream.body)
                if first is None:
                    await dispose_reservation(reservation)
                    return Response(status_code=499)
            except StopAsyncIteration:
                await dispose_reservation(reservation)
                return Response(content=b"", media_type=stream.media_type)
            return StreamingResponse(release_body(stream.body, first), media_type=stream.media_type)
        content = await collect_anthropic_body(stream.body)
        await dispose_reservation(reservation)
        return Response(content=content, media_type=stream.media_type)
    except AnthropicProxyError as exc:
        if grok_request:
            await settle_grok_proxy_error_reservation(reservation, exc)
        else:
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
            await dispose_reservation(reservation)
        raise
