from __future__ import annotations

import asyncio

from app.modules.proxy._service.http_bridge.helpers import _log_http_bridge_event
from app.modules.proxy._service.http_bridge.protocol import _HTTPBridgeServiceProtocol
from app.modules.proxy._service.http_bridge.service_stubs import _service_time
from app.modules.proxy._service.support import _HTTPBridgeSession, _HTTPBridgeSessionKey
from app.modules.proxy.affinity import _extract_model_class

_IDLE_CHECK_SECONDS = 5.0


class _HTTPBridgeIdleExpiryMixin(_HTTPBridgeServiceProtocol):
    def _start_http_bridge_idle_expiry(self) -> None:
        if self._http_bridge_idle_expiry_task is None:
            self._http_bridge_idle_expiry_task = asyncio.create_task(self._expire_idle_http_bridge_sessions())

    def _stop_http_bridge_idle_expiry(self) -> None:
        if self._http_bridge_idle_expiry_task is not None:
            self._http_bridge_idle_expiry_task.cancel()
            self._http_bridge_idle_expiry_task = None

    async def _expire_idle_http_bridge_sessions(self) -> None:
        """Close idle sessions on time without waiting for a new request. Stop when no session is left."""
        while self._http_bridge_idle_expiry_task is not None:
            await asyncio.sleep(_IDLE_CHECK_SECONDS)
            async with self._http_bridge_lock:
                expired = self._prune_http_bridge_sessions_locked(min_interval=0)
                self._schedule_http_bridge_session_closes(expired, reason="idle_expiry")
                if not self._http_bridge_sessions:
                    self._http_bridge_idle_expiry_task = None

    def _prune_http_bridge_sessions_locked(
        self, *, min_interval: float = _IDLE_CHECK_SECONDS
    ) -> list["_HTTPBridgeSession"]:
        now = _service_time().monotonic()
        if now - self._http_bridge_last_idle_prune_monotonic < min_interval:
            return []
        self._http_bridge_last_idle_prune_monotonic = now
        stale_keys: list[_HTTPBridgeSessionKey] = []
        for key, session in self._http_bridge_sessions.items():
            if session.reconnect_lock.locked():
                continue
            if session.closed:
                stale_keys.append(key)
                continue
            pending_count = self._http_bridge_pending_count_nowait(session)
            if pending_count or session.open_streams:
                continue
            if now - session.last_used_at < session.idle_ttl_seconds:
                continue
            stale_keys.append(key)
        sessions_to_close: list[_HTTPBridgeSession] = []
        for key in stale_keys:
            session = self._detach_http_bridge_session_locked(key)
            if session is not None:
                _log_http_bridge_event(
                    "evict_idle",
                    key,
                    account_id=session.account.id,
                    model=session.request_model,
                    cache_key_family=key.affinity_kind,
                    model_class=_extract_model_class(session.request_model) if session.request_model else None,
                )
                sessions_to_close.append(session)
        return sessions_to_close
