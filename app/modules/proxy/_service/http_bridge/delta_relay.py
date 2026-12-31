from __future__ import annotations

import asyncio
from typing import Any

from app.core.types import JsonValue
from app.core.utils.sse import parse_sse_data_json
from app.modules.proxy._service.http_bridge.lane_order import lane_event_request
from app.modules.proxy._service.support import _event_type_from_payload, _HTTPBridgeSession, _record_response_event
from app.modules.proxy.event_queue import EventQueue
from app.modules.proxy.plain_delta import PlainDelta

_VISIBLE_DELTA_TYPES = frozenset({"response.output_text.delta", "response.refusal.delta"})


async def relay_delta(service: Any, session: _HTTPBridgeSession, text: str) -> bool:
    delta = PlainDelta.from_upstream_text(text)
    if delta is None:
        return False
    async with session.pending_lock:
        request_state = lane_event_request(session.pending_requests, delta.event_type)
        if request_state is None:
            return False
        if delta.event_type in _VISIBLE_DELTA_TYPES:
            request_state.downstream_visible = True
    _record_response_event(request_state, delta.event_type)
    await service._maybe_touch_request_state_api_key_reservation(
        request_state,
        api_key=request_state.api_key,
        surface="http_bridge",
    )
    if request_state.event_queue is not None:
        await request_state.event_queue.put(delta)
    return True


async def next_event_block(events: EventQueue, timeout: float) -> str | None:
    return await asyncio.wait_for(events.get(), timeout) if events.empty else await events.get()


def read_event_block(event_block: str) -> tuple[dict[str, JsonValue] | None, str | None]:
    if isinstance(event_block, PlainDelta):
        return None, event_block.event_type
    payload = parse_sse_data_json(event_block)
    return payload, _event_type_from_payload(None, payload)
