from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from app.modules.proxy.response_create_dump_retention import MAX_DUMPS, prune_response_create_dumps
from tests.e2e.bridge_fixture import _MODEL, _bridge_server

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_MIB = 1024 * 1024
_DAY = 86400


def _add(folder: Path, name: str, *, mib: int = 1, days: float, metadata: bool = True) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    payload = folder / f"{name}.response-create.json.gz"
    with payload.open("wb") as file:
        file.truncate(mib * _MIB)
    files = [payload]
    if metadata:
        files.append(folder / f"{name}.meta.json")
        files[-1].write_text("{}")
    modified = time.time() - days * _DAY
    for path in files:
        os.utime(path, (modified, modified))


def _names(folder: Path) -> set[str]:
    return {path.name.split(".")[0] for path in folder.iterdir()}


async def _until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.05)


async def test_dumps_stay_within_age_and_size_limits(tmp_path: Path) -> None:
    async def silent_provider(upstream, request) -> None:
        return None

    folder = tmp_path / "debug/response-create-dumps"
    _add(folder, "expired", days=8)
    _add(folder, "interrupted", days=8, metadata=False)
    _add(folder, "recent", mib=60, days=1)
    _add(folder, "over the limit", mib=60, days=2)
    _add(folder, "being written", days=0, metadata=False)
    env = {"AGENT_LB_HTTP_BRIDGE_FIRST_EVENT_TIMEOUT_SECONDS": "1"}
    async with _bridge_server(tmp_path, silent_provider, env=env) as (client, _, _):
        await _until(lambda: _names(folder) == {"recent", "being written"})

        _add(folder, "older", mib=60, days=1.5)
        body = {"model": _MODEL, "input": "synthetic", "stream": True, "store": False}
        await client.post("/backend-api/codex/responses", headers={"session_id": "dump"}, json=body)
        await _until(lambda: "older" not in _names(folder))
        assert {"recent", "being written"} < _names(folder)
        assert len(_names(folder)) == 3 and len(list(folder.iterdir())) == 5


async def test_the_number_of_small_dumps_is_limited(tmp_path: Path) -> None:
    for number in range(MAX_DUMPS + 5):
        _add(tmp_path, f"{number:03}", mib=0, days=number / 1000)
    assert prune_response_create_dumps(tmp_path) == 5
    assert _names(tmp_path) == {f"{number:03}" for number in range(MAX_DUMPS)}
