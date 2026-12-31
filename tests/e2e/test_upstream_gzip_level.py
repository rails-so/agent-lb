from __future__ import annotations

import json
import os
import random
import subprocess
import sys

import aiohttp
import pytest
from aiohttp import web
from pydantic import ValidationError

from app.core.clients.upstream_body import post_json
from app.core.config.settings import Settings, get_settings

pytestmark = [pytest.mark.e2e]


def _synthetic_payload() -> dict:
    rng = random.Random(42)
    vocab = [f"tok_{i:04d}_{chr(97 + i % 26)}{chr(97 + (i * 7) % 26)}" for i in range(1000)]
    return {
        "model": "claude-sonnet-4-5",
        "messages": [
            {"role": "user", "content": " ".join(rng.choices(vocab, k=200))}
            for _ in range(40)
        ],
    }


def test_upstream_request_gzip_level_defaults_to_6_and_validates_bounds():
    assert get_settings().upstream_request_gzip_level == 6
    assert Settings(upstream_request_gzip_level=1).upstream_request_gzip_level == 1
    assert Settings(upstream_request_gzip_level=9).upstream_request_gzip_level == 9
    for bad in (0, 10, -1):
        with pytest.raises(ValidationError):
            Settings(upstream_request_gzip_level=bad)


@pytest.mark.asyncio
async def test_post_json_sends_valid_gzip_roundtrip_over_http():
    received: dict[str, object] = {}

    async def handler(request: web.Request) -> web.Response:
        raw_body = await request.read()
        received["content_encoding"] = request.headers.get("Content-Encoding")
        received["content_length"] = int(request.headers.get("Content-Length", "0"))
        received["decoded"] = json.loads(raw_body)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_post("/v1/messages", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    payload = _synthetic_payload()
    try:
        async with aiohttp.ClientSession() as session:
            async with post_json(
                session,
                f"http://127.0.0.1:{port}/v1/messages",
                json_body=payload,
                headers={"x-test": "1"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                assert resp.status == 200
    finally:
        await runner.cleanup()

    assert received["content_encoding"] == "gzip"
    assert received["decoded"] == payload
    assert isinstance(received["content_length"], int)
    assert received["content_length"] < len(json.dumps(payload).encode("utf-8"))


_LEVEL_SCRIPT = """
import asyncio, gzip, json, random
from app.core.clients.upstream_body import gzip_body, json_body_bytes
from app.core.config.settings import get_settings

rng = random.Random(42)
vocab = [f"tok_{i:04d}_{chr(97 + i % 26)}{chr(97 + (i * 7) % 26)}" for i in range(1000)]
payload = {"messages": [{"role": "user", "content": " ".join(rng.choices(vocab, k=200))} for _ in range(40)]}
raw = json_body_bytes(payload)

async def main():
    out = await gzip_body(raw, deadline=None)
    assert out is not None
    assert gzip.decompress(out) == raw
    print(json.dumps({"level": get_settings().upstream_request_gzip_level, "bytes": len(out)}))

asyncio.run(main())
"""


def test_env_var_controls_upstream_gzip_level():
    sizes = {}
    for level in (1, 3, 6):
        proc = subprocess.run(
            [sys.executable, "-c", _LEVEL_SCRIPT],
            env={**os.environ, "AGENT_LB_UPSTREAM_REQUEST_GZIP_LEVEL": str(level)},
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(proc.stdout.strip())
        assert info["level"] == level
        sizes[level] = info["bytes"]
    assert sizes[6] < sizes[1]
