from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from scripts import runtime_schema, systemd_handoff
from scripts.runtime_state import alert, epoch
from scripts.runtime_tree import Paths, run, utc

INSTALLING, HEALTHY, HELD, FAILED, STOPPED = "installing", "healthy", "held", "failed", "stopped"
DATABASE_AWAY = "the database cannot be read"
WATCH_S = 60
UNHEALTHY_S = 15
NOT_READY_S = 30
PROBE_EVERY_S = 2
DATABASE_WAIT = 10
FIRST_LATE_S = 30 * 60
REST_S = 30 * 60
REST_MAX_S = 4 * 3600


def record_file(paths: Paths) -> Path:
    return paths.root / "follow-release.json"


def read(paths: Paths) -> dict:
    try:
        found = json.loads(record_file(paths).read_text())
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def write(paths: Paths, rev: str, status: str, note: str = "", at: str | None = None) -> None:
    temp = record_file(paths).with_suffix(".tmp")
    temp.write_text(json.dumps({"rev": rev, "status": status, "at": utc() if at is None else at, "note": note}) + "\n")
    os.replace(temp, record_file(paths))


def watch_seconds() -> int:
    return int(os.environ.get("AGENT_LB_FOLLOW_WATCH_S") or WATCH_S)


def ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health/ready", timeout=5) as resp:
            return resp.status == 200
    except (OSError, ValueError):
        return False


def watch(units: list[str], port: int, *, was_ready: bool, seconds: float, database_answers: Callable[[], bool]) -> str:
    if seconds <= 0:
        return ""
    began = {unit: systemd_handoff.process_of(unit) for unit in units}
    end = time.monotonic() + seconds
    give_up = end + DATABASE_WAIT * seconds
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
        ready_at = now if serves or (answers and not database_answers()) else ready_at
        now = time.monotonic()
        if not serves and now >= give_up:
            return DATABASE_AWAY
        if not answers and now - healthy_at >= unhealthy_s:
            return f"no healthy answer on :{port} for {unhealthy_s:.0f}s"
        if not serves and now - ready_at >= not_ready_s:
            return f"not ready on :{port} for {not_ready_s:.0f}s, ready before the update"
        if now >= end and answers and serves:
            return ""
        time.sleep(PROBE_EVERY_S)


def database_check(paths: Paths, old: Path, context: tuple[dict[str, str], str] | None) -> Callable[[], bool]:
    return lambda: not runtime_schema.database_away(old, paths.runtime, context)


def rest(state: dict, now: float) -> str:
    before = state.get("went_back") or {}
    count = before.get("count", 0) + 1
    until = now + min(REST_S * 2 ** (count - 1), REST_MAX_S)
    state["went_back"] = {"count": count, "until": until}
    return time.strftime("%H:%M UTC", time.gmtime(until))


def resting(paths: Paths, state: dict, want: str) -> bool:
    went_back = state.get("went_back") or {}
    if time.time() >= went_back.get("until", 0):
        return False
    record = read(paths)
    if record.get("rev") != want and not went_back.get("told"):
        went_back["told"] = True
        until = time.strftime("%H:%M UTC", time.gmtime(went_back["until"]))
        text = f"origin/main {want[:12]} waits until {until}, because {str(record.get('rev'))[:12]} was put back"
        alert(paths, state, f"rest:{went_back['until']}", text)
    return True


def installed(state: dict) -> None:
    for key in ("behind_since", "waiting_for_first", "went_back"):
        state.pop(key, None)


def settle(paths: Paths, state: dict, want: str, units: list[str], port: int) -> None:
    record = read(paths)
    status = record.get("status")
    if not units or (status == HEALTHY and record.get("rev") != want):
        write(paths, want, HEALTHY, "no restart needed")
        return
    if record.get("rev") == want and status in {HEALTHY, FAILED, STOPPED}:
        return
    at = str(record.get("at")) if status == INSTALLING else ""
    write(paths, want, INSTALLING, "being watched", at)
    began = epoch(at) or 0.0
    old = [unit for unit in units if systemd_handoff.started_at(unit) < began]
    trouble = f"{', '.join(old)} still runs the old version" if old else ""
    if not trouble:
        context = runtime_schema.service_context(systemd_handoff.main_unit(units))
        check = database_check(paths, paths.runtime, context)
        trouble = watch(
            units, port, was_ready=bool(state.get("was_ready")), seconds=watch_seconds(), database_answers=check
        )
    if trouble == DATABASE_AWAY:
        alert_database(paths, state, want)
        return
    if not trouble:
        write(paths, want, HEALTHY, "confirmed by a watch")
        return
    write(paths, want, STOPPED, trouble)
    alert(paths, state, f"unconfirmed:{want}", f"origin/main {want[:12]} is installed but not healthy: {trouble}")


def alert_database(paths: Paths, state: dict, want: str) -> None:
    text = f"{DATABASE_AWAY} since the update to origin/main {want[:12]}; it stays, because the old one needs it too"
    alert(paths, state, f"database:{want}", text)


def first_allows(paths: Paths, state: dict, want: str) -> bool:
    command = os.environ.get("AGENT_LB_FOLLOW_FIRST_CMD")
    if not command:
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
        status = record.get("status")
        status = status if status in (INSTALLING, HEALTHY, HELD, FAILED, STOPPED) else "unreadable"
    if status == HEALTHY:
        state.get("waiting_for_first", {}).pop("rev", None)
        return True
    since = state.setdefault("behind_since", utc())
    waiting = state.get("waiting_for_first") or {}
    told = waiting.get("told", [])
    state["waiting_for_first"] = {"rev": want, "status": status, "told": told}
    late = time.time() - (epoch(since) or time.time()) >= FIRST_LATE_S
    kind = status if status in {FAILED, STOPPED} else "late" if late else ""
    if kind and kind not in told:
        told.append(kind)
        text = f"nothing new is installed here since {since}: the first server is {status} for origin/main {want[:12]}"
        alert(paths, state, f"first:{since}:{kind}", text)
    return False


def status_note(paths: Paths, state: dict, main: str) -> tuple[str, bool]:
    record = read(paths)
    note, bad = "", False
    if record.get("rev") == main and record.get("status") in {FAILED, STOPPED}:
        note, bad = f"; {record['status']}: {record.get('note', '')[:160]}", True
    if state.get("go_back_pending"):
        note += "; the old version starts once running answers finish"
        bad = True
    until = (state.get("went_back") or {}).get("until", 0)
    if time.time() < until:
        note += f"; a version was put back, the next one waits until {time.strftime('%H:%M UTC', time.gmtime(until))}"
        bad = True
    waiting = state.get("waiting_for_first") or {}
    if waiting.get("rev") == main and state.get("deployed") != main:
        note += f"; waits for the first server ({waiting.get('status')})"
    return note, bad
