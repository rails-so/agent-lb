from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from scripts import runtime_bin, runtime_plan, runtime_release, runtime_schema, systemd_handoff
from scripts import runtime_tree as tree
from scripts.runtime_state import alert, save, timed
from scripts.runtime_tree import Paths, log_line, utc

MAX_ATTEMPTS = 3
LABEL = "follow"
MOVED = "NOT started, because the database moved to a revision the old version refuses; it needs a fixed version"


@dataclass(frozen=True)
class Attempt:
    want: str
    before: str
    saved: Path
    old_lock: str
    units: list[str]
    context: tuple[dict[str, str], str] | None


def lb_restart(paths: Paths, saved: Path, want: str, why: str) -> tuple[int, list[str]]:
    cmd = [
        str(paths.bin_dir / "lb-restart"),
        "--reason",
        f"runtime-follow: origin/main {want[:12]} ({why})",
        "--backup",
        str(saved),
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        return done.returncode, (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [""]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, [str(exc)]


def switch(paths: Paths, state: dict, attempt: Attempt, why: str, cli_only: bool) -> tuple[int, list[str]]:
    if cli_only:
        log_line(paths, f"runtime-follow: cli-only host, no local service to restart for {attempt.want[:10]}")
        return 0, [""]
    if not attempt.units:
        return lb_restart(paths, attempt.saved, attempt.want, why)
    state["handoff_at"] = utc()
    save(paths, state)
    result = systemd_handoff.restart(attempt.units, paths)
    state.pop("handoff_at", None)
    return result


def deploy(
    paths: Paths, state: dict, want: str, manage_static: bool, bin_todo: list, why: str, *, cli_only: bool
) -> bool:
    attempts = state.setdefault("attempts", {})
    entry = attempts.setdefault(want, {"count": 0})
    entry["count"] += 1
    entry["last"] = utc()
    units = (
        [] if cli_only else systemd_handoff.without_front(os.environ.get("AGENT_LB_FOLLOW_SYSTEMD_UNITS", "").split())
    )
    port = systemd_handoff.health_port()
    was_ready = state["was_ready"] = bool(units) and runtime_release.ready(port)
    with timed(state, "backup"):
        saved = tree.backup(paths, LABEL)
        runtime_bin.save(bin_todo, saved / "bin")
        attempt = Attempt(
            want=want,
            before=state.get("deployed") or "unknown",
            saved=saved,
            old_lock=tree.lock_sha(paths.runtime),
            units=units,
            context=runtime_schema.service_context(systemd_handoff.main_unit(units)) if units else None,
        )
    report = runtime_bin.BinReport()
    runtime_release.write(paths, want, runtime_release.INSTALLING)
    try:
        with timed(state, "install"):
            tree.apply(paths, manage_static=manage_static)
            tree.sync_venv(paths)
            runtime_bin.install(bin_todo, report)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return failed(paths, state, attempt, f"install step failed: {exc}", ran=False, touched=False)
    log_line(
        paths,
        f"sync ok {want[:10]} (runtime-follow{', bin ' + ','.join(report.refreshed) if report.refreshed else ''})",
    )
    with timed(state, "restart_and_health"):
        rc, tail = switch(paths, state, attempt, why, cli_only)
    if rc == systemd_handoff.HELD and units:
        return held(paths, state, attempt, tail[0][:200])
    if rc:
        touched = bool(units) and rc != systemd_handoff.UNTOUCHED
        return failed(paths, state, attempt, f"restart rc={rc}: {tail[0][:200]}", touched=touched)
    state["restarted_at"] = utc()
    if units:
        check = runtime_release.database_check(paths, saved / "runtime", attempt.context)
        with timed(state, "watch"):
            trouble = runtime_release.watch(
                units,
                port,
                was_ready=was_ready,
                seconds=runtime_release.watch_seconds(),
                database_answers=check,
            )
        if trouble == runtime_release.DATABASE_AWAY:
            runtime_release.alert_database(paths, state, want)
            state.update(deployed=want, deployed_at=utc())
            return False
        if trouble:
            if runtime_schema.database_revision(saved / "runtime", paths.runtime, attempt.context):
                entry["count"] = MAX_ATTEMPTS
            elif check():
                trouble += "; the old code could not run to check the database"
            return failed(paths, state, attempt, trouble, touched=True)
    runtime_release.write(paths, want, runtime_release.HEALTHY)
    if units and tail[0]:
        alert(paths, state, f"ceiling:{want}", f"update to origin/main {want[:12]}: {tail[0]}")
    for key in (*runtime_plan.PENDING_KEYS, "drift_since", "alerted", "go_back_pending"):
        state.pop(key, None)
    state.update(deployed=want, deployed_at=utc(), in_sync=True, drift_paths=0, drift_sample=[])
    attempts.pop(want, None)
    runtime_release.installed(state)
    tree.prune_backups(paths, LABEL)
    return True


def put_back(paths: Paths, state: dict, attempt: Attempt) -> str:
    try:
        with timed(state, "restore"):
            tree.restore(paths, attempt.saved)
            runtime_bin.put_back(attempt.saved / "bin", paths.bin_dir)
            if tree.lock_sha(paths.runtime) == attempt.old_lock:
                tree.sync_venv(paths)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return f"RESTORE FAILED ({exc}); backup {attempt.saved}"
    return ""


def held(paths: Paths, state: dict, attempt: Attempt, why: str) -> bool:
    restored = put_back(paths, state, attempt) or "restored"
    entry = state["attempts"][attempt.want]
    entry["count"] -= 1
    entry["error"] = why
    tree.prune_backups(paths, LABEL)
    runtime_release.write(paths, attempt.want, runtime_release.HELD, why)
    if restored == "restored" and not systemd_handoff.has_primary(attempt.units):
        entry.pop("last")
        return False
    alert(
        paths,
        state,
        f"held:{attempt.want}",
        f"update to origin/main {attempt.want[:12]} waits: {why}; disk {restored}",
    )
    return False


def failed(paths: Paths, state: dict, attempt: Attempt, why: str, *, ran: bool = True, touched: bool) -> bool:
    want = attempt.want
    entry = state["attempts"][want]
    entry["error"] = why
    unsafe = ""
    if attempt.units and ran:
        unsafe = runtime_schema.why_not_back(attempt.saved / "runtime", paths.runtime, attempt.context)
    if unsafe:
        entry["count"] = MAX_ATTEMPTS
    status = runtime_release.FAILED
    if unsafe and touched:
        status = runtime_release.STOPPED
        outcome = f"NOT put back, because {unsafe}; it needs a fixed version or a database restore by hand"
    else:
        trouble = put_back(paths, state, attempt)
        if trouble:
            outcome = trouble
        elif touched:
            outcome = "disk restored; " + start_old(paths, state, attempt.units, attempt.context)
            if MOVED not in outcome:
                until = runtime_release.rest(state, time.time())
                outcome += f"; later versions wait until {until}, or use --force for a fix"
        else:
            outcome = f"live primary kept serving {attempt.before[:12]}; disk restored"
        if unsafe:
            outcome += f"; do not restart it, because {unsafe}"
    if MOVED in outcome:
        status = runtime_release.STOPPED
    runtime_release.write(paths, want, status, f"{why}; {outcome}")
    alert(
        paths,
        state,
        f"deploy:{want}:{entry['count']}",
        f"deploy of origin/main {want[:12]} failed (attempt {entry['count']}/{MAX_ATTEMPTS}): {why}; {outcome}",
    )
    return False


def start_old(paths: Paths, state: dict, units: list[str], context: tuple[dict[str, str], str] | None = None) -> str:
    units = systemd_handoff.without_front(units)
    context = runtime_schema.service_context(systemd_handoff.main_unit(units)) or context
    if runtime_schema.moved_past(paths.runtime, paths.runtime, context):
        for key in ("go_back_pending", "went_back"):
            state.pop(key, None)
        runtime_release.write(paths, runtime_release.read(paths).get("rev", ""), runtime_release.STOPPED, MOVED)
        return MOVED
    rc, tail = systemd_handoff.restart(units, paths, going_back=True)
    if rc == systemd_handoff.HELD:
        state.setdefault("go_back_pending", utc())
        return "the old version starts once running answers finish"
    state.pop("go_back_pending", None)
    if rc:
        return f"THE OLD VERSION DID NOT START: {tail[0][:200]}"
    log_line(paths, "runtime-follow: the old version is running again")
    return "the old version is running again"


def finish_going_back(paths: Paths, state: dict, units: list[str]) -> None:
    if state.get("go_back_pending"):
        outcome = start_old(paths, state, units)
        alert(paths, state, f"back:{outcome}", f"going back: {outcome}")
