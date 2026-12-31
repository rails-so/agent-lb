from __future__ import annotations

import asyncio
import gzip
import logging
import re
from hashlib import sha256
from pathlib import Path

import pytest

from app.core.clients.proxy import ProxyResponseError
from app.core.config.settings import get_settings
from app.modules.proxy._service.response_create import _enforce_response_create_size_limit
from app.modules.proxy._service.response_create_diagnostics import _note_oversized_response_create
from app.modules.proxy._service.support import _WebSocketRequestState
from tests.e2e.test_http_bridge_receipts import _MODEL, _bridge_fixture

pytestmark = [pytest.mark.e2e]

_PRIVATE = "private-words-7f3a91"


def _state(request_text: str) -> _WebSocketRequestState:
    return _WebSocketRequestState(
        request_id="ws_1",
        model="gpt-x",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=0.0,
        request_text=request_text,
        transport="http",
    )


@pytest.mark.asyncio
async def test_a_turn_without_a_first_event_leaves_notes_but_no_text(tmp_path: Path) -> None:
    async with _bridge_fixture(tmp_path) as (client, creates):
        answer = await client.post(
            "/backend-api/codex/responses",
            headers={"session_id": "notes-fixture", "User-Agent": "codex_cli_rs/0.101.0"},
            json={"model": _MODEL, "input": _PRIVATE, "stream": True, "store": False},
        )
        assert "bridge_first_event_timeout" in answer.text
        await asyncio.wait_for(creates.get(), timeout=3)
    for path in filter(Path.is_file, tmp_path.rglob("*")):
        raw = path.read_bytes()
        content = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
        assert _PRIVATE.encode() not in content, path
    log = (tmp_path / "server.log").read_text()
    assert re.search(r"Noted first-event-timeout response\.create .*bytes=\d+ sha256=[0-9a-f]{64}", log)
    assert not (tmp_path / "debug").exists()


def test_a_request_that_is_too_large_is_only_noted(caplog: pytest.LogCaptureFixture) -> None:
    text = _PRIVATE + "x" * get_settings().upstream_response_create_max_bytes
    folder = get_settings().data_dir / "debug" / "response-create-dumps"
    before = sorted(folder.glob("*"))
    with caplog.at_level(logging.WARNING), pytest.raises(ProxyResponseError):
        _enforce_response_create_size_limit(_state(text))
    assert sha256(text.encode()).hexdigest() in caplog.text and _PRIVATE not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _note_oversized_response_create(
            _state(text),
            account_id_value="a",
            error_code="stream_incomplete",
            error_message=f"close 1009 message too big: {_PRIVATE}",
        )
    assert "Noted oversized response.create" in caplog.text and _PRIVATE not in caplog.text
    assert sorted(folder.glob("*")) == before
