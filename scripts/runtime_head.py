from __future__ import annotations

import os
import subprocess
import time

from scripts import runtime_tree as tree
from scripts.runtime_tree import Paths, run

MAIN = "refs/heads/main"


def scan_seconds() -> int:
    return int(os.environ.get("AGENT_LB_FOLLOW_SCAN_S") or "0")


def look(paths: Paths) -> str:
    try:
        done = run(["git", "-C", str(paths.src), "ls-remote", "--exit-code", "origin", MAIN], timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    found = done.stdout.split()
    return found[0] if done.returncode == 0 and len(found) == 2 and found[1] == MAIN else ""


def settled(state: dict, head: str) -> bool:
    return bool(
        head
        and state.get("deployed") == head
        and state.get("in_sync")
        and time.time() - state.get("last_scan", 0) < scan_seconds()
    )


def fetch(paths: Paths, head: str) -> str | None:
    if not head:
        return tree.fetch_main(paths)
    try:
        if tree.origin_main(paths) == head:
            return None
    except RuntimeError:
        pass
    try:
        done = run(
            ["git", "-C", str(paths.src), "fetch", "--quiet", "origin", f"+{MAIN}:refs/remotes/origin/main"],
            timeout=120,
        )
        if done.returncode == 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return tree.fetch_main(paths)
