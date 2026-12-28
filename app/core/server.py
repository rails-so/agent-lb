from __future__ import annotations

import socket
import sys
from typing import Any

import uvicorn
from uvicorn.protocols.websockets.wsproto_impl import WSProtocol

from app.core import shutdown as shutdown_state

STARTUP_FAILURE = 3


def _leave_open() -> None:
    return None


class DrainingServer(uvicorn.Server):
    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        shutdown_state.set_draining()
        for connection in list(self.server_state.connections):
            if isinstance(connection, WSProtocol) and _closes_itself_between_answers(connection):
                setattr(connection, "shutdown", _leave_open)
        await super().shutdown(sockets)


def _closes_itself_between_answers(connection: WSProtocol) -> bool:
    return connection.handshake_complete and connection.scope["path"].endswith("/responses")


def serve(app: str, **options: Any) -> None:
    server = DrainingServer(uvicorn.Config(app, **options))
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)
