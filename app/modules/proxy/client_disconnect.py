from __future__ import annotations

import asyncio
from collections.abc import Awaitable

from anyio import CancelScope
from fastapi import Request, Response

from app.modules.proxy.constants import logger


async def respond_unless_disconnected(request: Request, response: Awaitable[Response]) -> Response:
    """Cancel the work for a response when the client leaves before the response starts."""

    async def cancel_on_disconnect() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        scope.cancel()

    with CancelScope() as scope:
        watcher = asyncio.create_task(cancel_on_disconnect())
        try:
            return await response
        finally:
            watcher.cancel()
    logger.info("client_disconnected_before_response path=%s", request.url.path)
    return Response(status_code=499)
