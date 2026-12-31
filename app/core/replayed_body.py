from __future__ import annotations

from starlette.types import Message, Receive


class ReplayedBody:
    """Give a complete request body to the application once, without keeping a reference to it."""

    def __init__(self, body: bytes, receive: Receive) -> None:
        self._body: bytes | None = body
        self._receive = receive

    async def __call__(self) -> Message:
        if self._body is None:
            return await self._receive()
        body, self._body = self._body, None
        return {"type": "http.request", "body": body, "more_body": False}
