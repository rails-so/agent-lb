from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from scripts import systemd_handoff

VERSIONS = "app/db/alembic/versions"
REVISION = re.compile(r"^revision(?:\s*:\s*[^=]+)?\s*=\s*[\"']([^\"']+)[\"']", re.MULTILINE)


def revisions(code: Path) -> set[str]:
    return {name for file in (code / VERSIONS).glob("*.py") for name in REVISION.findall(file.read_text())}


def service_context(unit: str) -> tuple[dict[str, str], str] | None:
    pid = systemd_handoff.process_of(unit)[0]
    try:
        entries = Path("/proc", pid, "environ").read_bytes().split(b"\0")
        env = dict(os.fsdecode(entry).split("=", 1) for entry in entries if b"=" in entry)
        return env, os.readlink(f"/proc/{pid}/cwd")
    except (OSError, ValueError):
        return None


def why_not_back(old: Path, runtime: Path, context: tuple[dict[str, str], str] | None) -> str:
    known = revisions(old)
    if not revisions(runtime) - known:
        return ""
    if context is None:
        return "the new version brings a database migration and the service settings could not be read"
    env, cwd = context
    try:
        done = subprocess.run(
            [str(runtime / ".venv/bin/agent-lb-db"), "current"],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        done = None
    current = done.stdout.split() if done and done.returncode == 0 else []
    if len(current) == 1 and current[0] in known:
        return ""
    if len(current) == 1:
        return "the database already moved to a revision the old version refuses"
    return "the new version brings a database migration and the database revision could not be read"
