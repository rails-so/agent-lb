from __future__ import annotations

import asyncio
import gzip
import logging
import re
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select
from starlette.requests import Request

from app.core.clients.proxy import ProxyResponseError
from app.core.config.settings import get_settings
from app.db.request_models import RequestLog
from app.db.session import SessionLocal
from app.modules.proxy._service.response_create import _enforce_response_create_size_limit
from app.modules.proxy._service.response_create_diagnostics import _note_oversized_response_create
from app.modules.proxy._service.support import _WebSocketRequestState
from app.modules.proxy.gemini_errors import GeminiGatewayError, gemini_error_response
from app.modules.proxy.response_errors import logged_error_json_response
from app.modules.request_logs.repository import RequestLogsRepository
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
    assert not (get_settings().data_dir / "debug").exists()


def test_a_provider_error_reaches_the_client_but_only_its_code_reaches_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    request = Request({"type": "http", "method": "POST", "path": "/v1/responses", "headers": []})
    message = f"Invalid value: {_PRIVATE}"
    error = {"error": {"code": "invalid_value", "message": message, "type": "invalid_request_error"}}
    with caplog.at_level(logging.INFO):
        answers = [
            logged_error_json_response(request, 400, error),
            gemini_error_response(request, GeminiGatewayError(400, message, code="invalid_value")),
        ]
    assert all(_PRIVATE.encode() in bytes(answer.body) for answer in answers)
    assert caplog.text.count("code=invalid_value") == 2 and _PRIVATE not in caplog.text


@pytest.mark.asyncio
async def test_a_stored_failure_keeps_its_text_only_for_limits_sign_in_and_outages(db_setup: object) -> None:
    kept = [
        ("rate_limit_exceeded", None),
        ("upstream_unavailable", 200),
        ("stream_error_overloaded_error", None),
        ("upstream_401", None),
        ("upstream_529", None),
        ("permission_error", None),
        ("token_expired", None),
        ("upstream_error", 503),
    ]
    dropped = [
        ("validation_error", 400),
        ("upstream_400", None),
        ("upstream_404", 404),
        ("upstream_error", None),
        ("server_error", 520),
        ("never_seen_before", None),
    ]
    async with SessionLocal() as session:
        assert (await session.execute(select(RequestLog))).first() is None
        logs = RequestLogsRepository(session)
        for number, (code, status) in enumerate(kept + dropped):
            await logs.add_log(
                account_id=None,
                request_id=f"stored-text-{number}",
                model=_MODEL,
                input_tokens=None,
                output_tokens=None,
                latency_ms=1,
                status="error",
                error_code=code,
                error_message=_PRIVATE,
                failure_detail=_PRIVATE,
                upstream_status_code=status,
            )
    async with SessionLocal() as session:
        stored = {row.request_id: row for row in (await session.execute(select(RequestLog))).scalars()}
    for number, (code, _) in enumerate(kept + dropped):
        row = stored[f"stored-text-{number}"]
        expected = _PRIVATE if number < len(kept) else None
        assert (row.error_code, row.error_message, row.failure_detail) == (code, expected, expected)
