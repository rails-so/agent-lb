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


def database_revision(old: Path, runtime: Path, context: tuple[dict[str, str], str] | None) -> str:
    if context is None:
        return ""
    env, cwd = context
    try:
        done = subprocess.run(
            [str(runtime / ".venv/bin/python"), "-P", "-m", "app.db.migrate", "current"],
            env={**env, "PYTHONPATH": str(old)},
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    found = done.stdout.split()
    return found[0] if done.returncode == 0 and len(found) == 1 else ""


def moved_past(old: Path, runtime: Path, context: tuple[dict[str, str], str] | None) -> bool:
    known = revisions(old)
    current = database_revision(old, runtime, context) if known else ""
    return current not in {"", "none", *known}


def why_not_back(old: Path, runtime: Path, context: tuple[dict[str, str], str] | None) -> str:
    known = revisions(old)
    if not revisions(runtime) - known:
        return ""
    current = database_revision(old, runtime, context)
    if current in known:
        return ""
    if current:
        return "the database already moved to a revision the old version refuses"
    return "the new version brings a database migration and the database revision could not be read"
