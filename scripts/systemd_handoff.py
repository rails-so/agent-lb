from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from app.core.shutdown_budget import minimum_exit_timeout
from scripts.runtime_tree import Paths, log_line

PRIMARY_UNIT = "agent-lb"
GRACEFUL = "UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN"
DEFAULT_GRACEFUL_S = 75.0
FRONT_UNIT = "agent-lb-front"
FRONT_SCRIPT = Path("scripts/agent-lb-front.mjs")
STANDBY_UNIT = "agent-lb-standby"
STANDBY_PORT = 2459
HEALTHY_WAIT_S = 120
HEALTHY_AFTER_RESTART_S = 90
FRONT_WAIT_S = 10
UNLIMITED_STOP_S = 7 * 86400
HELD = 75
UNTOUCHED = 76
STANDBY_UP, STANDBY_ABSENT, STANDBY_UNHEALTHY = "up", "absent", "unhealthy"
STOP_MARGIN_S = 60
CRASH_LOOP = 3
_UNITS_S = {"w": 604800, "d": 86400, "h": 3600, "min": 60, "s": 1, "ms": 0.001}

Log = Callable[[str], None]


def front_digest(runtime: Path) -> str:
    try:
        return hashlib.sha256((runtime / FRONT_SCRIPT).read_bytes()).hexdigest()
    except OSError:
        return ""


def without_front(units: list[str]) -> list[str]:
    return [unit for unit in units if unit.removesuffix(".service") != FRONT_UNIT]


def front_changed(units: list[str], front_before: str, front_after: str) -> bool:
    return without_front(units) != units and front_before != front_after


def _systemctl(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)


def has_primary(units: list[str]) -> bool:
    return any(unit.removesuffix(".service") == PRIMARY_UNIT for unit in units)


def main_unit(units: list[str]) -> str:
    return next((unit for unit in units if has_primary([unit])), units[0])


def health_url() -> str:
    return os.environ.get("AGENT_LB_FOLLOW_HEALTH_URL") or "http://127.0.0.1:2477/health"


def health_port() -> int:
    return urlsplit(health_url()).port or 80


def process_of(unit: str) -> tuple[str, str]:
    try:
        shown = _systemctl("show", unit, "-p", "MainPID", "-p", "NRestarts").stdout
    except (OSError, subprocess.TimeoutExpired):
        return "", ""
    marks = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    return marks.get("MainPID", ""), marks.get("NRestarts", "")


def started_at(unit: str) -> float:
    try:
        shown = _systemctl("show", unit, "-p", "ActiveEnterTimestamp", "--timestamp=unix", "--value").stdout
        return float(shown.strip().lstrip("@"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def stop_budget(unit: str) -> float:
    shown = _systemctl("show", unit, "-p", "TimeoutStopUSec", "--value").stdout.strip()
    needed = minimum_exit_timeout({GRACEFUL: str(int(drain_seconds(unit) or DEFAULT_GRACEFUL_S))})
    return max(UNLIMITED_STOP_S if shown == "infinity" else parse_span(shown), needed)


def parse_span(text: str) -> float:
    return sum(float(value) * _UNITS_S[unit] for value, unit in re.findall(r"([\d.]+)(w|d|h|min|ms|s)\b", text))


def drain_seconds(unit: str) -> float | None:
    pid = _systemctl("show", unit, "-p", "MainPID", "--value").stdout.strip()
    try:
        entries = Path("/proc", pid, "environ").read_bytes().split(b"\0")
        found = [entry for entry in entries if entry.startswith(f"{GRACEFUL}=".encode())]
        return float(found[0].split(b"=", 1)[1]) if found else DEFAULT_GRACEFUL_S
    except (OSError, ValueError):
        return None


def drained_for(unit: str) -> float:
    shown = _systemctl("show", unit, "-p", "ActiveExitTimestampMonotonic", "-p", "InactiveEnterTimestampMonotonic")
    marks = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
    try:
        began, ended = (int(marks[key]) for key in ("ActiveExitTimestampMonotonic", "InactiveEnterTimestampMonotonic"))
    except (KeyError, ValueError):
        return 0.0
    return max(0.0, (ended - began) / 1_000_000)


def answers_running(port: int) -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/internal/drain/status", timeout=5) as resp:
            checks = json.load(resp)["checks"]
            sockets = int(checks["websockets"])
            return int(checks["in_flight"]) - sockets + int(checks.get("answering_websockets", sockets))
    except (OSError, ValueError, KeyError, TypeError):
        return 1 if healthy(port) else 0


def edge_busy(units: list[str], health_url: str) -> bool:
    if has_primary(units):
        return False
    return bool(units) and answers_running(urlsplit(health_url).port or 80) > 0


def healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            return resp.status == 200
    except (OSError, ValueError):
        return False


def _wait(ready: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if ready():
            return True
        time.sleep(0.5)
    return ready()


def _comes_up(unit: str, port: int, seconds: float) -> bool:
    before = _restarts(unit)
    _wait(lambda: healthy(port) or _restarts(unit) - before >= CRASH_LOOP, seconds)
    return healthy(port)


def _restarts(unit: str) -> int:
    count = process_of(unit)[1]
    return int(count) if count.isdigit() else 0


def _front(front_state: Path) -> dict:
    try:
        if time.time() - front_state.stat().st_mtime > 5:
            return {}
        return json.loads(front_state.read_text())
    except (OSError, ValueError):
        return {}


def standby_busy(units: list[str], paths: Paths) -> bool:
    if not has_primary(units):
        return False
    state = _front(paths.root.parent / "state" / "front.json")
    return state.get("preferred") == STANDBY_PORT or state.get("open_by_port", {}).get(str(STANDBY_PORT), 0) > 0


def prefer(front_state: Path, port: int) -> bool:
    if not _wait(lambda: bool(_front(front_state).get("preferred_file")), FRONT_WAIT_S):
        return False
    state = _front(front_state)
    if port not in state.get("upstreams", []):
        return False
    target = Path(state["preferred_file"])
    temp = target.with_suffix(".tmp")
    temp.write_text(f"{port}\n")
    os.replace(temp, target)
    return _wait(lambda: _front(front_state).get("preferred") == port, FRONT_WAIT_S)


def _standby_command(primary: str, log_dir: Path) -> list[str]:
    shown = _systemctl(
        "show", primary, "-p", "ExecStart", "-p", "WorkingDirectory", "-p", "EnvironmentFiles", "-p", "Environment"
    ).stdout
    props: dict[str, str] = {}
    for key, value in (line.split("=", 1) for line in shown.splitlines() if "=" in line):
        props[key] = f"{props[key]}\n{value}" if key in props else value
    found = re.search(r"argv\[\]=(.*?) ;", props.get("ExecStart", ""))
    if found is None:
        raise RuntimeError(f"{primary} shows no ExecStart")
    args = found.group(1).split()
    if "--port" in args:
        args[args.index("--port") + 1] = str(STANDBY_PORT)
    else:
        args += ["--port", str(STANDBY_PORT)]
    log_file = log_dir / "agent-lb-standby.log"
    command = [
        "systemd-run",
        "--user",
        f"--unit={STANDBY_UNIT}",
        "--collect",
        "--quiet",
        f"--property=StandardOutput=append:{log_file}",
        f"--property=StandardError=append:{log_file}",
        f"--property=TimeoutStopSec={stop_budget(primary):.0f}",
        "--property=Restart=on-failure",
        "--property=RestartSec=3",
    ]
    if props.get("WorkingDirectory"):
        command.append(f"--working-directory={props['WorkingDirectory']}")
    command += [
        f"--property=EnvironmentFile={path}"
        for path in re.findall(r"(\S+) \(ignore_errors=", props.get("EnvironmentFiles", ""))
    ]
    command += [f"--setenv={entry}" for entry in shlex.split(props.get("Environment", ""))]
    return [*command, "/usr/bin/env", "AGENT_LB_METRICS_ENABLED=false", *args]


def start_standby(primary: str, log_dir: Path, log: Log, *, wait_for_old: bool) -> str:
    if healthy(STANDBY_PORT):
        log(f"standby already serving on :{STANDBY_PORT}; using it")
        return STANDBY_UP
    if _systemctl("is-active", STANDBY_UNIT).stdout.strip() in {"active", "activating", "deactivating"}:
        if not wait_for_old:
            log("the last standby still finishes its answers; restarting in place")
            return STANDBY_ABSENT
        _systemctl("stop", STANDBY_UNIT, timeout=stop_budget(STANDBY_UNIT) + STOP_MARGIN_S)
    _systemctl("reset-failed", STANDBY_UNIT)
    try:
        done = subprocess.run(_standby_command(primary, log_dir), capture_output=True, text=True, timeout=60)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        log(f"standby start failed: {exc}")
        return STANDBY_ABSENT
    if done.returncode:
        log(f"standby start failed: {(done.stderr or '').strip()[:200]}")
        return STANDBY_ABSENT
    if _comes_up(STANDBY_UNIT, STANDBY_PORT, HEALTHY_WAIT_S):
        log(f"standby healthy on :{STANDBY_PORT}")
        return STANDBY_UP
    log(f"standby did not become healthy on :{STANDBY_PORT}; stopping it")
    _systemctl("stop", "--no-block", STANDBY_UNIT)
    return STANDBY_UNHEALTHY


def recover(units: list[str], paths: Paths) -> None:
    front_state = paths.root.parent / "state" / "front.json"
    if not has_primary(units):
        return
    port = health_port()
    if _front(front_state).get("preferred") == STANDBY_PORT and healthy(port) and prefer(front_state, port):
        _systemctl("stop", "--no-block", STANDBY_UNIT)
        log_line(paths, f"front back on :{port} after an interrupted update; standby stopping")


def restart(units: list[str], paths: Paths, *, going_back: bool = False) -> tuple[int, list[str]]:
    port = health_port()
    primary = next((unit for unit in units if unit.removesuffix(".service") == PRIMARY_UNIT), None)
    front_state = paths.root.parent / "state" / "front.json"

    def log(line: str) -> None:
        log_line(paths, line)

    def terminate(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous_handler = signal.signal(signal.SIGTERM, terminate)
    handoff = False
    try:
        if primary is not None:
            standby = start_standby(primary, paths.root.parent, log, wait_for_old=not going_back)
            if standby == STANDBY_UNHEALTHY and not going_back:
                return UNTOUCHED, ["the new version never became healthy on the standby; nothing was restarted"]
            handoff = standby == STANDBY_UP
            if handoff and not prefer(front_state, STANDBY_PORT):
                log(f"front would not prefer :{STANDBY_PORT}; restarting in place")
                _systemctl("stop", "--no-block", STANDBY_UNIT)
                handoff = False
            if handoff:
                log(f"front now prefers standby :{STANDBY_PORT}")
        if not handoff and answers_running(port) > 0:
            return HELD, ["answers are running and nothing else can take new requests; not restarted"]
        main = main_unit(units)
        ceiling = drain_seconds(main)
        try:
            budget = sum(stop_budget(unit) for unit in units)
            done = _systemctl("restart", *units, timeout=budget + 4 * STOP_MARGIN_S)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, [str(exc)]
        note = ""
        if ceiling is not None and drained_for(main) >= ceiling:
            note = f"drain ceiling of {ceiling:.0f}s reached; answers still running were cut"
        if done.returncode:
            lines = (done.stderr or "").strip().splitlines()
            return done.returncode, [lines[-1] if lines else ""]
        if _comes_up(main, port, HEALTHY_AFTER_RESTART_S):
            return 0, [note]
        return 1, [f"{health_url()} not healthy after systemctl restart"]
    finally:
        if handoff and healthy(port):
            if prefer(front_state, port):
                _systemctl("stop", "--no-block", STANDBY_UNIT)
                log(f"front back on :{port}; standby on :{STANDBY_PORT} stopping")
            else:
                log(f"front did not move back to :{port}; standby keeps serving")
        elif handoff:
            log(f":{port} unhealthy; standby keeps serving on :{STANDBY_PORT}")
        signal.signal(signal.SIGTERM, previous_handler)
