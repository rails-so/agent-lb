from __future__ import annotations

import calendar
import json
import os
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager

from app.core.thread_delivery import send
from scripts.runtime_tree import Paths, log_line


@contextmanager
def timed(state: dict, stage: str) -> Iterator[None]:
    start = time.monotonic()
    try:
        yield
    finally:
        state.setdefault("stage_ms", {})[stage] = round((time.monotonic() - start) * 1000, 1)


def epoch(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def load(paths: Paths) -> dict:
    try:
        return json.loads(paths.state.read_text())
    except (OSError, ValueError):
        return {}


def save(paths: Paths, state: dict) -> None:
    temp = paths.state.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    os.replace(temp, paths.state)


def alert(paths: Paths, state: dict, key: str, text: str) -> None:
    if state.get("alerted") == key:
        return
    state["alerted"] = key
    log_line(paths, f"ALERT runtime-follow: {text}")
    target = os.environ.get("AGENT_LB_FOLLOW_ALERT_TO")
    if target:
        try:
            send(target, text)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
