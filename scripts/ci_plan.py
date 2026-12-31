from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import checked_tree

SERVER_JOBS = ("python", "e2e", "frontend", "package")
INERT = ("docs/", "news/", "clients/macos-menubar/")
SHIPPED_DOCS = {"README.md"}
MACOS = ("clients/macos-menubar/",)
PROOF_TRIES = 3


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def ref_exists(ref: str) -> bool:
    return (
        bool(ref.strip("0"))
        and not subprocess.run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], capture_output=True).returncode
    )


def base_of(event: str) -> str:
    if event == "pull_request":
        candidate = os.environ.get("PR_BASE_SHA", "")
        return git("merge-base", candidate, "HEAD") if ref_exists(candidate) else ""
    candidate = os.environ.get("PUSH_BEFORE_SHA", "")
    if ref_exists(candidate):
        return candidate
    return git("rev-parse", "HEAD~1") if ref_exists("HEAD~1") else ""


def changed_since(base: str) -> list[str]:
    if not base:
        return []
    paths = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", base, "HEAD"])
    return [os.fsdecode(path) for path in paths.split(b"\0") if path]


def inert(path: str) -> bool:
    return path.startswith(INERT) or ("/" not in path and path.endswith(".md") and path not in SHIPPED_DOCS)


def plan(event: str, base: str, changed: list[str], reused: str) -> dict[str, str]:
    everything = event != "pull_request" or not base or not all(inert(path) for path in changed)
    server = "run" if everything and not reused else "skip"
    macos = "run" if not reused and any(path.startswith(MACOS) for path in changed) else "skip"
    return {
        "guards": "skip" if reused else "run",
        **dict.fromkeys(SERVER_JOBS, server),
        "macos_menubar": macos,
        "base": base,
        "reused": reused,
    }


def reusable(sha: str) -> str:
    for left in reversed(range(PROOF_TRIES)):
        try:
            return checked_tree.proof(sha)
        except checked_tree.NotProven as exc:
            print(f"every check runs again: {exc}")
        if left:
            time.sleep(2)
    return ""


def main() -> int:
    event = os.environ["EVENT_NAME"]
    base = base_of(event)
    changed = changed_since(base)
    reused = reusable(git("rev-parse", "HEAD")) if event == "push" else ""
    outputs = plan(event, base, changed, reused)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as fh:
        fh.writelines(f"{key}={value}\n" for key, value in outputs.items())
    if reused:
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as fh:
            fh.write(f"These exact files already passed every check in {reused}\n")
    print("plan:", outputs)
    print("changed files:", len(changed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
