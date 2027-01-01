from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from tests.e2e.test_http_bridge_receipts import _MODEL, _bridge_fixture

pytestmark = [pytest.mark.e2e]

_PRIVATE = "private words 7f3a91"
_REAL_MODELS = ("claude-opus-5-6", "claude-sonnet-5[1m]", "gpt-6.2-sol", "k3.1-pro", "glm-5.2", "kimi-for-coding")
_CRASH = """
import asyncio, gc, logging, socket, sqlite3, ssl, sys, threading
from sqlalchemy.exc import OperationalError
import httpx
from pydantic import BaseModel
from app.core.runtime_logging import configure_runtime_logging
configure_runtime_logging()
words, *models = sys.argv[1:]
log = logging.getLogger("app")
class Shape(BaseModel):
    count: int
try:
    try:
        Shape.model_validate({"count": words})
    except ValueError as exc:
        raise RuntimeError(words) from exc
except RuntimeError:
    logging.getLogger("uvicorn.error").error("Exception in ASGI application", exc_info=True)
    log.exception("model=%s error=%s", words, "no account for " + words)
try:
    raise ConnectionRefusedError(111, words)
except OSError:
    log.exception("Connection failed")
class Hostile(OSError):
    def __bool__(self):
        raise RuntimeError(words)
class Unequal:
    def __eq__(self, other):
        raise RuntimeError(words)
missing = sqlite3.OperationalError(words)
missing.sqlite_errorname = "SQLITE_ERROR"
for error in (
    OSError(words, "x"),
    OSError(10**30, words),
    ssl.SSLCertVerificationError(1, words),
    socket.gaierror(socket.EAI_NONAME, words),
    OperationalError(words, {"text": words}, missing),
):
    try:
        try:
            raise Hostile(words)
        except OSError:
            raise error
    except Exception:
        log.exception("Odd error")
        log.error("%s %s", words)
log.info("model=%s text=%s", Unequal(), words)
def crash():
    raise RuntimeError(words)
thread = threading.Thread(target=crash)
thread.start()
thread.join()
logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5", "GET", "/v1/a?note=" + words, "1.1", 200)
logging.getLogger("httpx").info('HTTP Request: %s %s "%s %d %s"', "GET", httpx.URL("http://x/b?note=c d"), "HTTP/1.1", 200, "OK")
class Garbage:
    def __init__(self):
        self.itself = self
    def __del__(self):
        raise RuntimeError(words)
def litter():
    for _ in range(4000):
        Garbage()
gc.set_threshold(5)
litterer = threading.Thread(target=litter)
litterer.start()
while litterer.is_alive():
    log.info("model=%s", models[0])
litterer.join()
gc.set_threshold(700)
for model in (*models, "claude-no-such-model", "gpt-" + words, "gpt-" + "1-" * 60, "gpt-555-867-5309", "pro-max-high"):
    log.info("100%% requested_model=%s status=%s", model, 200)
async def background():
    raise RuntimeError(words)
async def main():
    task = asyncio.create_task(background())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    del task
    gc.collect()
asyncio.run(main())
"""


@pytest.mark.parametrize("log_format", ["text", "json"])
def test_a_crash_leaves_its_type_and_place_but_no_words(log_format: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", _CRASH, _PRIVATE, *_REAL_MODELS],
        capture_output=True,
        text=True,
        timeout=60,
        env={"AGENT_LB_LOG_FORMAT": log_format, "PYTHONPATH": ":".join(sys.path), "HOME": "/nonexistent"},
    )
    assert done.returncode == 0, done.stderr
    for part in (
        "ValidationError",
        "RuntimeError",
        "Exception in ASGI application",
        "ConnectionRefusedError: [Errno 111] Connection refused",
        "socket.gaierror: EAI_NONAME",
        "sqlalchemy.exc.OperationalError: OperationalError: SQLITE_ERROR",
        "HTTP Request: GET http://x/b ",
        "A background thread crashed",
        "An error could not be raised",
        "A log line could not be written: app:",
        "A log line was withheld",
        "Task exception was never retrieved",
        "model=unknown error=no account for unknown",
        *(f"100% requested_model={model} status=200" for model in _REAL_MODELS),
    ):
        assert part in done.stderr, part
    assert done.stderr.count("requested_model=unknown status=200") == 5
    assert log_format == "json" or "GET /v1/a HTTP/1.1" in done.stdout
    assert _PRIVATE not in done.stderr + done.stdout


@pytest.mark.asyncio
async def test_a_refused_request_leaves_only_known_values(tmp_path: Path) -> None:
    turn = {"role": "user", "content": _PRIVATE}
    async with _bridge_fixture(tmp_path) as (client, _):
        answers = [
            await client.post(path, json=body, headers={"User-Agent": f"{_PRIVATE}/1"})
            for path, body in (
                (
                    "/v1/responses",
                    {
                        "model": f"gpt-{_PRIVATE}",
                        "messages": [turn, {"role": _PRIVATE, "content": "x"}],
                        "tools": [{"type": "function", "name": _PRIVATE}, {"type": _PRIVATE}],
                        "include": [_PRIVATE, "reasoning.encrypted_content"],
                        _PRIVATE: 1,
                    },
                ),
                ("/backend-api/codex/responses", {"model": _MODEL, "input": {_PRIVATE: _PRIVATE}}),
                (
                    "/backend-api/codex/responses",
                    {
                        "model": f"gpt-{_PRIVATE}",
                        "input": [turn, {"role": _PRIVATE, "content": "x"}],
                        "tools": [{"type": "function", "name": _PRIVATE}, {"type": _PRIVATE}],
                        "include": [_PRIVATE, "reasoning.encrypted_content"],
                        "stream": _PRIVATE,
                        _PRIVATE: 1,
                    },
                ),
                ("/v1/chat/completions", {"model": _MODEL, "messages": [{"role": _PRIVATE, "content": _PRIVATE}]}),
                ("/v1/messages", {"model": _PRIVATE, "messages": _PRIVATE}),
            )
        ]
    log = (tmp_path / "server.log").read_text()
    assert all(400 <= answer.status_code < 500 for answer in answers), [answer.text for answer in answers]
    assert _PRIVATE not in log
    for part in (
        "responses_payload_rejected",
        "model=unknown keys=include,input,model,stream,tools,unknown include=reasoning.encrypted_content,unknown",
        "roles=unknown,user tools=function,unknown input=list/2 useragent=unknown",
    ):
        assert part in log, part


@pytest.mark.asyncio
async def test_an_address_is_logged_without_what_follows_its_question_mark(tmp_path: Path) -> None:
    async with _bridge_fixture(tmp_path) as (client, _):
        await client.get("/health?note=private-7f3a91")
        await client.post("/v1/models/none:generateContent?alt=sse&note=private-7f3a91", json={})
        address = str(client.base_url.join("/no-such-socket?note=private-7f3a91")).replace("http", "ws", 1)
        with pytest.raises((OSError, WebSocketException)):
            async with connect(address, proxy=None, open_timeout=5):
                pass
    log = (tmp_path / "server.log").read_text()
    assert '"WebSocket /no-such-socket" 403' in log
    assert "private-7f3a91" not in log
