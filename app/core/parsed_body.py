from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi.routing import APIRoute
from starlette.requests import Request
from starlette.types import Scope

from app.core.context_parts.capture import measure_body

_SCOPE_KEY = "agent_lb.parsed_body"


@dataclass(slots=True)
class _ParsedBody:
    raw: bytes
    value: Any


def hand_over_parsed_body(scope: Scope, raw: bytes, value: Any) -> None:
    scope[_SCOPE_KEY] = [_ParsedBody(raw, value)]


class _ParsedBodyRequest(Request):
    async def body(self) -> bytes:
        """Return a body that arrived in one part without copying it."""
        if not hasattr(self, "_body"):
            self._body = b"".join([chunk async for chunk in self.stream() if chunk])
        return self._body

    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            handed = self.scope.get(_SCOPE_KEY)
            parsed = handed.pop() if handed else None
            if parsed is not None and parsed.raw == await self.body():
                self._json = parsed.value
            await measure_body(await super().json())
        return self._json

    def release_body(self) -> None:
        self.__dict__.pop("_body", None)
        self.__dict__.pop("_json", None)


class ParsedBodyRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_parsed(request: Request):
            parsed = _ParsedBodyRequest(request.scope, request.receive, request._send)
            try:
                return await handle(parsed)
            finally:
                parsed.release_body()

        return handle_parsed
