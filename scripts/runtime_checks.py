from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from scripts import checked_tree
from scripts.runtime_tree import Paths, log_line, run

PROOF_TRIES = 8


def verified(paths: Paths, want: str, state: dict) -> bool:
    receipt = os.environ.get("AGENT_LB_FOLLOW_CHECKED_REV")
    if receipt:
        try:
            file = Path(receipt)
            if not file.is_absolute() or any(
                file.resolve().is_relative_to(root.resolve()) for root in (paths.src, paths.stage, paths.runtime)
            ):
                raise RuntimeError("checked revision must be outside source, stage and runtime")
            return file.read_text().strip() == want
        except (OSError, UnicodeError):
            return False
    if state.get("check_retry_rev") == want and time.time() < state.get("check_retry_at", 0):
        return False
    state["check_retry_rev"] = want
    state["check_retry_at"] = time.time() + 60
    try:
        result = run(
            [
                "gh",
                "run",
                "list",
                "--workflow",
                "ci.yml",
                "--event",
                "push",
                "--branch",
                "main",
                "--commit",
                want,
                "--limit",
                "1",
                "--json",
                "headSha,status,conclusion",
            ],
            cwd=paths.src,
            timeout=15,
        )
        if result.returncode:
            raise RuntimeError("cannot read main CI status")
        runs = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("main CI status unavailable") from exc
    passed = runs == [{"headSha": want, "status": "completed", "conclusion": "success"}]
    if passed or not runs or runs[0].get("status") != "completed":
        state.pop("check_retry_rev", None)
        state.pop("check_retry_at", None)
        passed = passed or same_files_passed(paths, want, state)
    return passed


def same_files_passed(paths: Paths, want: str, state: dict) -> bool:
    tries = state.get("proof_tries") or {}
    count = tries.get("count", 0) if tries.get("rev") == want else 0
    if count >= PROOF_TRIES:
        return False
    state["proof_tries"] = {"rev": want, "count": count + 1}
    try:
        run_url = checked_tree.proof(want, paths.src)
    except checked_tree.NotProven as exc:
        state["proof_tries"]["why"] = str(exc)
        return False
    state.pop("proof_tries")
    log_line(paths, f"runtime-follow: {want[:10]} has exactly the files that passed in {run_url}")
    return True
