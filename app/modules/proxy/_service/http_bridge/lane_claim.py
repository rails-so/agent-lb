from __future__ import annotations

import asyncio
from typing import Any

from app.core.clients.proxy import ProxyResponseError
from app.core.errors import openai_error
from app.modules.proxy._service.http_bridge.socket_errors import BRIDGE_SOCKET_RETIRED
from app.modules.proxy._service.support import _HTTPBridgeSession, _WebSocketRequestState

BRIDGE_LANE_BUSY = "bridge_lane_busy"
LANE_POLL_SECONDS = 0.05
LANE_WAIT_SECONDS = 600.0


def lane_busy_error() -> ProxyResponseError:
    message = "Another answer is still running on this upstream connection"
    return ProxyResponseError(503, openai_error(BRIDGE_LANE_BUSY, message, error_type="server_error"))


def claim_lane(session: _HTTPBridgeSession, request_state: _WebSocketRequestState) -> None:
    if session.pending_requests or session.lane_settling:
        raise lane_busy_error()
    session.pending_requests.append(request_state)


def is_lane_busy(exc: ProxyResponseError) -> bool:
    return exc.payload["error"].get("code") == BRIDGE_LANE_BUSY


def can_leave_lane(request_state: _WebSocketRequestState) -> bool:
    return request_state.previous_response_id is None or bool(
        request_state.proxy_injected_previous_response_id
        and request_state.fresh_upstream_request_is_retry_safe
        and request_state.fresh_upstream_request_text
    )


def text_off_lane(request_state: _WebSocketRequestState, text_data: str) -> str:
    if request_state.previous_response_id is None or request_state.fresh_upstream_request_text is None:
        return text_data
    request_state.previous_response_id = None
    request_state.proxy_injected_previous_response_id = False
    request_state.request_text = request_state.fresh_upstream_request_text
    return request_state.fresh_upstream_request_text


async def submit_in_turn(
    service: Any,
    session: _HTTPBridgeSession,
    *,
    request_state: _WebSocketRequestState,
    text_data: str,
    queue_limit: int,
) -> None:
    deadline = asyncio.get_running_loop().time() + LANE_WAIT_SECONDS
    while True:
        try:
            await service._submit_http_bridge_request(
                session, request_state=request_state, text_data=text_data, queue_limit=queue_limit
            )
            return
        except ProxyResponseError as exc:
            if can_leave_lane(request_state) and exc.payload["error"].get("code") == BRIDGE_SOCKET_RETIRED:
                raise lane_busy_error() from exc
            if not is_lane_busy(exc) or can_leave_lane(request_state):
                raise
            if asyncio.get_running_loop().time() >= deadline:
                raise
        await asyncio.sleep(LANE_POLL_SECONDS)
        while session.pending_requests and not session.closed and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(LANE_POLL_SECONDS)
