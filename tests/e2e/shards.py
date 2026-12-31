from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path

DURATIONS = Path(__file__).with_name("durations.json")
UNMEASURED_S = 0.5


def split(nodeids: Iterable[str], count: int, seconds: dict[str, float]) -> list[list[str]]:
    shards: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for nodeid in sorted(set(nodeids), key=lambda name: (-seconds.get(name, UNMEASURED_S), name)):
        lightest = loads.index(min(loads))
        shards[lightest].append(nodeid)
        loads[lightest] += seconds.get(nodeid, UNMEASURED_S)
    return shards


def chosen(nodeids: Iterable[str], shard: str) -> set[str]:
    parsed = re.fullmatch(r"(\d+)/(\d+)", shard)
    if not parsed or not 1 <= int(parsed[1]) <= int(parsed[2]):
        raise ValueError(f"AGENT_LB_E2E_SHARD must look like 3/10, not {shard!r}")
    return set(split(nodeids, int(parsed[2]), json.loads(DURATIONS.read_text()))[int(parsed[1]) - 1])
