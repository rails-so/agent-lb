from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi.routing import APIRoute
from starlette.requests import Request
from starlette.types import Scope

_SCOPE_KEY = "agent_lb.parsed_body"


@dataclass(slots=True)
class _ParsedBody:
    raw: bytes
    value: Any


def hand_over_parsed_body(scope: Scope, raw: bytes, value: Any) -> None:
    scope[_SCOPE_KEY] = [_ParsedBody(raw, value)]


class _ParsedBodyRequest(Request):
    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            handed = self.scope.get(_SCOPE_KEY)
            parsed = handed.pop() if handed else None
            if parsed is not None and parsed.raw == await self.body():
                self._json = parsed.value
        return await super().json()


class ParsedBodyRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_parsed(request: Request):
            return await handle(_ParsedBodyRequest(request.scope, request.receive, request._send))

        return handle_parsed
