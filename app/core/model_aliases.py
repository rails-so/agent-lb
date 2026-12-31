from __future__ import annotations

import json
from contextvars import ContextVar
from fnmatch import fnmatchcase
from functools import partial

from starlette.responses import JSONResponse
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config.settings import get_settings
from app.core.model_payloads import rewrite_models
from app.core.parsed_body import hand_over_parsed_body

requested_model_alias: ContextVar[str | None] = ContextVar("requested_model_alias", default=None)
_ROUTE_MATCH_CACHE: dict[tuple[int, tuple[int, ...], str, str | None, str], bool] = {}
_ROUTE_MATCH_CACHE_MAX = 256


def _matches_proxy_route(scope: Scope, path: str) -> bool:
    app = scope["app"]
    routes = app.routes
    key = (id(app), tuple(id(route) for route in routes), scope["type"], scope.get("method"), path)
    cached = _ROUTE_MATCH_CACHE.get(key)
    if cached is not None:
        return cached
    route_scope = {**scope, "path": path}
    matched = any(
        getattr(getattr(route, "endpoint", None), "__module__", "").startswith("app.modules.proxy.")
        and route.matches(route_scope)[0] == Match.FULL
        for route in routes
    )
    if len(_ROUTE_MATCH_CACHE) >= _ROUTE_MATCH_CACHE_MAX:
        _ROUTE_MATCH_CACHE.clear()
    _ROUTE_MATCH_CACHE[key] = matched
    return matched


def model_is_excluded(model: str) -> bool:
    patterns = get_settings().excluded_model_patterns
    normalized = model.strip().lower()
    if normalized != model and normalized.startswith("gpt-") and any(fnmatchcase(normalized, p) for p in patterns):
        return True
    return any(fnmatchcase(model, pattern) for pattern in patterns)


def resolve_model(model: str) -> str:
    return get_settings().model_aliases.get(model, model)


def model_is_visible(model: str) -> bool:
    return not model_is_excluded(model) and not model_is_excluded(resolve_model(model))


def model_error(model: str, anthropic: bool = False) -> JSONResponse:
    error = {"type": "invalid_request_error", "message": f"Model '{model}' is excluded by operator policy"}
    if anthropic:
        return JSONResponse({"type": "error", "error": error}, status_code=400)
    return JSONResponse({"error": {**error, "code": "model_not_allowed", "param": "model"}}, status_code=400)


class ModelExcluded(ValueError):
    pass


class Aliases:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        settings = get_settings()
        has_policy = bool(settings.model_aliases or settings.excluded_model_patterns)
        if scope.get("method") != "POST" and not (scope["type"] == "websocket" and has_policy):
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "").rstrip("/")
        if not _matches_proxy_route(scope, path):
            await self.app(scope, receive, send)
            return
        token = requested_model_alias.set(None)
        try:
            if scope["type"] == "websocket":

                async def receive_frame() -> Message:
                    message = await receive()
                    if message["type"] != "websocket.receive":
                        return message
                    raw = message.get("text") or message.get("bytes")
                    if not isinstance(raw, (str, bytes)):
                        return message
                    try:
                        body = json.loads(raw)
                    except (ValueError, TypeError):
                        return message
                    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
                        return message
                    model = body["model"]
                    if not model_is_visible(model):
                        await send(
                            {
                                "type": "websocket.send",
                                "text": json.dumps({"type": "error", **json.loads(bytes(model_error(model).body))}),
                            }
                        )
                        return await receive_frame()
                    target = resolve_model(model)
                    requested_model_alias.set(model if target != model else None)
                    if target == model and isinstance(raw, str):
                        return message
                    body["model"] = target
                    return {"type": "websocket.receive", "text": json.dumps(body)}

                await self.app(scope, receive_frame, send)
                return
            limit = max(settings.max_decompressed_body_bytes, settings.max_decompressed_responses_body_bytes)
            first = await receive()
            if first["type"] == "http.disconnect":
                return
            first_chunk = first.get("body", b"")
            if len(first_chunk) > limit:
                await JSONResponse(
                    {"error": {"type": "invalid_request_error", "message": "Request body too large"}},
                    status_code=413,
                )(scope, receive, send)
                return
            if not first.get("more_body", False):
                raw = first_chunk if isinstance(first_chunk, bytes) else bytes(first_chunk)
            else:
                chunks = bytearray(first_chunk)
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunks.extend(message.get("body", b""))
                    if len(chunks) > limit:
                        await JSONResponse(
                            {"error": {"type": "invalid_request_error", "message": "Request body too large"}},
                            status_code=413,
                        )(scope, receive, send)
                        return
                    if not message.get("more_body", False):
                        break
                raw = bytes(chunks)

            def rewrite(model: str) -> str:
                if not model_is_visible(model):
                    raise ModelExcluded(model)
                target = resolve_model(model)
                if target != model:
                    requested_model_alias.set(model)
                return target

            content_type = next((v for k, v in scope["headers"] if k.lower() == b"content-type"), b"")
            try:
                rewritten = (
                    rewrite_models(raw, content_type, rewrite, partial(hand_over_parsed_body, scope))
                    if has_policy
                    else raw
                )
            except ModelExcluded as exc:
                await model_error(str(exc), "/messages" in path)(scope, receive, send)
                return
            if rewritten != raw:
                raw = rewritten
                scope["headers"] = [(k, v) for k, v in scope["headers"] if k.lower() != b"content-length"]
                scope["headers"].append((b"content-length", str(len(raw)).encode()))
            delivered = False

            async def receive_body() -> Message:
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                return {"type": "http.request", "body": raw, "more_body": False}

            await self.app(scope, receive_body, send)
        finally:
            requested_model_alias.reset(token)
