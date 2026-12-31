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


def ask_old_code(old: Path, runtime: Path, context: tuple[dict[str, str], str] | None, question: str) -> str | None:
    if context is None:
        return None
    env, cwd = context
    try:
        done = subprocess.run(
            [str(runtime / ".venv/bin/python"), "-P", "-m", "app.db.migrate", question],
            env={**env, "PYTHONPATH": str(old)},
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def database_revision(old: Path, runtime: Path, context: tuple[dict[str, str], str] | None) -> str:
    found = (ask_old_code(old, runtime, context, "current") or "").split()
    return found[0] if len(found) == 1 else ""


def database_away(old: Path, runtime: Path, context: tuple[dict[str, str], str] | None) -> bool:
    if database_revision(old, runtime, context):
        return False
    return ask_old_code(old, runtime, context, "--help") is not None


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
