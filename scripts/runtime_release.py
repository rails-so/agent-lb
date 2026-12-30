from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import urllib.request
from pathlib import Path

from scripts import systemd_handoff
from scripts.runtime_state import alert, epoch
from scripts.runtime_tree import Paths, run, utc

INSTALLING, HEALTHY, FAILED, STOPPED = "installing", "healthy", "failed", "stopped"
WATCH_S = 60
UNHEALTHY_S = 15
NOT_READY_S = 30
PROBE_EVERY_S = 2
FIRST_LATE_S = 30 * 60


def record_file(paths: Paths) -> Path:
    return paths.root / "follow-release.json"


def read(paths: Paths) -> dict:
    try:
        found = json.loads(record_file(paths).read_text())
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def write(paths: Paths, rev: str, status: str, note: str = "") -> None:
    temp = record_file(paths).with_suffix(".tmp")
    temp.write_text(json.dumps({"rev": rev, "status": status, "at": utc(), "note": note}) + "\n")
    os.replace(temp, record_file(paths))


def watch_seconds() -> int:
    return int(os.environ.get("AGENT_LB_FOLLOW_WATCH_S") or WATCH_S)


def ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health/ready", timeout=5) as resp:
            return resp.status == 200
    except (OSError, ValueError):
        return False


def watch(units: list[str], port: int, *, was_ready: bool, seconds: float) -> str:
    if seconds <= 0:
        return ""
    began = {unit: systemd_handoff.process_of(unit) for unit in units}
    end = time.monotonic() + seconds
    unhealthy_s, not_ready_s = min(UNHEALTHY_S, seconds), min(NOT_READY_S, seconds)
    healthy_at = ready_at = time.monotonic()
    while True:
        for unit, process in began.items():
            now_running = systemd_handoff.process_of(unit)
            if process[0] and now_running[0] and now_running != process:
                return f"{unit} stopped or restarted by itself after the switch"
        now = time.monotonic()
        answers, serves = systemd_handoff.healthy(port), not was_ready or ready(port)
        healthy_at = now if answers else healthy_at
        ready_at = now if serves else ready_at
        now = time.monotonic()
        if not answers and now - healthy_at >= unhealthy_s:
            return f"no healthy answer on :{port} for {unhealthy_s:.0f}s"
        if not serves and now - ready_at >= not_ready_s:
            return f"not ready on :{port} for {not_ready_s:.0f}s, ready before the update"
        if now >= end and answers and serves:
            return ""
        time.sleep(PROBE_EVERY_S)


def settle(paths: Paths, state: dict, want: str, units: list[str], port: int) -> None:
    record = read(paths)
    if record.get("rev") != want or not units:
        write(paths, want, HEALTHY, "no restart needed")
        return
    if record.get("status") != INSTALLING:
        return
    began = epoch(record.get("at")) or 0.0
    old = [unit for unit in units if systemd_handoff.started_at(unit) < began]
    trouble = f"{', '.join(old)} still runs the old version" if old else ""
    trouble = trouble or watch(units, port, was_ready=False, seconds=watch_seconds())
    if not trouble:
        write(paths, want, HEALTHY, "confirmed after an interrupted update")
        return
    write(paths, want, STOPPED, trouble)
    alert(paths, state, f"interrupted:{want}", f"update to origin/main {want[:12]} was interrupted: {trouble}")


def first_allows(paths: Paths, state: dict, want: str) -> bool:
    command = os.environ.get("AGENT_LB_FOLLOW_FIRST_CMD")
    if not command:
        state.pop("waiting_for_first", None)
        return True
    try:
        done = run(shlex.split(command), timeout=15)
        record = json.loads(done.stdout) if done.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        record = {}
    if not isinstance(record, dict) or not record:
        status = "unreadable"
    elif record.get("rev") != want:
        status = "behind"
    else:
        status = str(record.get("status"))
    if status == HEALTHY:
        state.pop("waiting_for_first", None)
        return True
    waiting = state.get("waiting_for_first") or {}
    if waiting.get("rev") != want:
        waiting = {"rev": want, "since": utc()}
    state["waiting_for_first"] = {**waiting, "status": status}
    late = time.time() - (epoch(waiting["since"]) or time.time()) >= FIRST_LATE_S
    if status in {FAILED, STOPPED} or late:
        alert(
            paths,
            state,
            f"first:{want}:{status}",
            f"origin/main {want[:12]} is not installed here: the first server is {status}",
        )
    return False


def status_note(paths: Paths, state: dict, main: str) -> tuple[str, bool]:
    record = read(paths)
    note, bad = "", False
    if record.get("rev") == main and record.get("status") in {FAILED, STOPPED}:
        note, bad = f"; {record['status']}: {record.get('note', '')[:160]}", True
    if state.get("go_back_pending"):
        note += "; the old version starts once running answers finish"
        bad = True
    waiting = state.get("waiting_for_first") or {}
    if waiting.get("rev") == main:
        note += f"; waits for the first server ({waiting.get('status')})"
    return note, bad
