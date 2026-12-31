from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextvars import Context, copy_context
from typing import Any

from starlette.types import Message
from starlette.websockets import WebSocket


class DownstreamInbox:
    """Read one client message ahead, so that a disconnect is seen while other work is in progress.

    The read can set context variables, such as the requested model alias. They apply to the caller only when it
    receives the message, so that a message read ahead does not change the request in progress.
    """

    def __init__(self, websocket: WebSocket) -> None:
        self._websocket = websocket
        self._read: asyncio.Task[Message] | None = None
        self._before = Context()

    def _reading(self) -> asyncio.Task[Message]:
        if self._read is None:
            self._before = copy_context()
            self._read = asyncio.create_task(self._websocket.receive(), context=self._before.copy())
        return self._read

    @property
    def disconnected(self) -> bool:
        read = self._read
        return (
            read is not None
            and read.done()
            and not read.cancelled()
            and (read.exception() is not None or read.result()["type"] == "websocket.disconnect")
        )

    async def receive(self, timeout: float) -> Message:
        """Return the next message. After a timeout, the read continues and the next call returns its message."""
        read = self._reading()
        await asyncio.wait({read}, timeout=timeout)
        if not read.done():
            raise TimeoutError
        self._read = None
        for variable, value in read.get_context().items():
            if variable not in self._before or self._before[variable] is not value:
                variable.set(value)
        return read.result()

    async def until_disconnect[T](self, work: Coroutine[Any, Any, T]) -> T | None:
        """Run work and return its result, or cancel it and return None if the client disconnects first."""
        task = asyncio.create_task(work)
        try:
            await asyncio.wait({task, self._reading()}, return_when=asyncio.FIRST_COMPLETED)
            if not self.disconnected:
                await asyncio.wait({task})
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task})
        return None if task.cancelled() else task.result()

    def close(self) -> None:
        if self._read is not None:
            self._read.cancel()
