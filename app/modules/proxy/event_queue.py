from __future__ import annotations

import asyncio
from collections.abc import Iterable

MAX_QUEUED_CHARS = 8 * 1024 * 1024


class EventQueue:
    """Response events that the client has not read yet, in order. None ends the response.

    put() never waits, so that errors and the end of a response always arrive. The provider reader calls
    wait_until_read() before it reads more.
    """

    def __init__(self) -> None:
        self._events: asyncio.Queue[str | None] = asyncio.Queue()
        self._chars = 0
        self._read = asyncio.Event()

    @property
    def empty(self) -> bool:
        return self._events.empty()

    @property
    def full(self) -> bool:
        return self._chars > MAX_QUEUED_CHARS

    async def put(self, event: str | None) -> None:
        self._chars += len(event or "")
        self._events.put_nowait(event)

    async def get(self) -> str | None:
        event = await self._events.get()
        self._chars -= len(event or "")
        self._read.set()
        return event

    def discard(self) -> None:
        """Drop the events of a client that left, and let the provider reader continue."""
        self._events = asyncio.Queue()
        self._chars = 0
        self._read.set()

    async def wait_until_read(self) -> None:
        self._read.clear()
        await self._read.wait()


async def client_keeps_reading(queues: Iterable[EventQueue | None], timeout: float) -> bool:
    """Wait while a queue is full. Return False if its client accepts no complete event for the timeout."""
    for queue in [queue for queue in queues if queue is not None]:
        while queue.full:
            try:
                await asyncio.wait_for(queue.wait_until_read(), timeout)
            except TimeoutError:
                return False
    return True
