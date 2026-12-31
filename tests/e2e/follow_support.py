from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

FOLLOW = Path(__file__).resolve().parents[2] / "scripts/runtime_follow.py"

SERVICE = """
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
plan = json.loads(Path(sys.argv[1], "app/service.json").read_text())
base = Path(sys.argv[1]).parent
if plan.get("migrates_to"):
    (base / "database").write_text(plan["migrates_to"])
if plan.get("needs") and (base / "database").read_text() not in plan["needs"]:
    sys.exit(3)
if plan.get("crashes"):
    sys.exit(4)
if "dies_after" in plan:
    threading.Timer(plan["dies_after"], lambda: os._exit(5)).start()
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        answers = (base / "answers").read_text() if (base / "answers").exists() else "0"
        serves = plan.get("ready", True) and not (base / "database-away").exists()
        ready = self.path != "/health/ready" or serves
        body = json.dumps({"version": plan["version"], "checks": {"in_flight": answers, "websockets": "0"}}).encode()
        self.send_response(200 if ready else 503)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), Handler).serve_forever()
"""

SYSTEMCTL = """#!{python}
import os, signal, subprocess, sys
from pathlib import Path
base, args = Path({base!r}), sys.argv[2:]
standby = "agent-lb-standby" in args
pid_file, log = base / ("standby-pid" if standby else "pid"), base / "systemctl.log"
with log.open("a") as fh:
    fh.write(" ".join(args) + "\\n")
def alive(pid):
    try:
        return Path("/proc", pid, "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False
pid = pid_file.read_text() if pid_file.exists() else "0"
if args[0] == "restart":
    if alive(pid):
        os.kill(int(pid), signal.SIGKILL)
    child = subprocess.Popen([sys.executable, str(base / "service.py"), str(base / "runtime"), {port!r}],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, cwd=base, env={{"PATH": os.environ["PATH"], "MARK": "service"}})
    pid_file.write_text(str(child.pid))
elif args[0] == "show" and "ExecStart" in args:
    print("ExecStart={{ argv[]=service ; }}")
elif args[0] == "stop" and alive(pid):
    os.kill(int(pid), signal.SIGKILL)
elif args[0] == "show" and args[1] == "agent-lb-standby":
    count = base / "standby-restarts"
    count.write_text(str(int(count.read_text() if count.exists() else 0) + 1))
    print(f"MainPID=0\\nNRestarts={{count.read_text()}}")
elif args[0] == "show" and "MainPID" in args:
    pid = pid if alive(pid) else "0"
    print(pid if "--value" in args else f"MainPID={{pid}}\\nNRestarts=0")
elif args[0] == "show" and "ActiveEnterTimestamp" in args:
    print(f"@{{int(pid_file.stat().st_mtime)}}")
elif args[0] == "show" and "TimeoutStopUSec" in args:
    print("2min")
"""


STANDBY = """#!{python}
import os, subprocess, sys
from pathlib import Path
base = Path({base!r})
child = subprocess.Popen([sys.executable, str(base / "service.py"), str(base / "runtime"), "2459"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, cwd=base)
(base / "standby-pid").write_text(str(child.pid))
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Host:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.src, self.runtime, self.root = base / "source", base / "runtime", base / "follow"
        self.port = free_port()
        self.receipt = base / "checked"
        tools = base / "tools"
        for path in (self.src / "app", self.runtime / ".venv/bin", base / "bin", tools):
            path.mkdir(parents=True)
        self.service = SERVICE
        (base / "service.py").write_text(SERVICE)
        (base / "database").write_text("one")
        self.tool("systemctl", SYSTEMCTL.format(python=sys.executable, base=str(base), port=str(self.port)))
        (self.runtime / ".venv/bin/agent-lb").touch()
        current = self.runtime / ".venv/bin/python"
        current.write_text(
            f'#!/bin/sh\ntest "$MARK" = service && test ! -e {base}/probe-broken || exit 1\n'
            f'test "$*" = "-P -m app.db.migrate --help" && exit 0\n'
            f'test "$*" = "-P -m app.db.migrate current" '
            f"&& test ! -e {base}/database-away && cat {base}/database\n"
        )
        current.chmod(0o755)
        self.env = {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "HOME": os.environ["HOME"],
            "AGENT_LB_REPO_MIRROR": str(base / "no-mirror"),
            "AGENT_LB_FOLLOW_ROOT": str(self.root),
            "AGENT_LB_RUNTIME_DIR": str(self.runtime),
            "AGENT_LB_SYNC_SRC": str(self.src),
            "AGENT_LB_BIN_DIR": str(base / "bin"),
            "AGENT_LB_FOLLOW_CHECKED_REV": str(self.receipt),
            "AGENT_LB_FOLLOW_SYSTEMD_UNITS": "edge",
            "AGENT_LB_FOLLOW_HEALTH_URL": f"http://127.0.0.1:{self.port}/health",
            "AGENT_LB_FOLLOW_WATCH_S": "3",
        }
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.name", "Follower Test")
        self.git("config", "user.email", "follower@example.invalid")
        self.git("remote", "add", "origin", str(self.src))
        (self.src / "pyproject.toml").touch()
        (self.runtime / "pyproject.toml").touch()

    def tool(self, name: str, text: str) -> None:
        path = self.base / "tools" / name
        path.write_text(text)
        path.chmod(0o755)

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=self.src, text=True, timeout=10).strip()

    def release(self, version: str, *, migration: str = "", **plan: object) -> str:
        (self.src / "app/service.json").write_text(json.dumps({"version": version, **plan}))
        if migration:
            versions = self.src / "app/db/alembic/versions"
            versions.mkdir(parents=True, exist_ok=True)
            (versions / f"{migration}.py").write_text(f'revision = "{migration}"\n')
        self.git("add", ".")
        self.git("commit", "-qm", version)
        rev = self.git("rev-parse", "HEAD")
        self.receipt.write_text(rev)
        state = self.root / "follow-state.json"
        if state.exists():
            state.write_text(json.dumps({**self.state(), "restart_candidate_at": time.time() - 60}))
        return rev

    def change_state(self, **values: object) -> None:
        (self.root / "follow-state.json").write_text(json.dumps({**self.state(), **values}))

    def end_rest(self) -> None:
        self.change_state(went_back={**self.state()["went_back"], "until": 0})

    def follow(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(FOLLOW), *args],
            env=self.env,
            cwd=self.base,
            capture_output=True,
            text=True,
            timeout=90,
        )

    def install(self, version: str, **plan: object) -> str:
        rev = self.release(version, **plan)
        done = self.follow("tick")
        assert done.returncode == 0, (done.stderr, self.state())
        assert self.running() == version
        return rev

    def wait_for(self, port: int) -> None:
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)

    def running(self) -> str:
        deadline = time.monotonic() + 5
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as resp:
                    return json.load(resp)["version"]
            except OSError:
                if time.monotonic() > deadline:
                    return ""
                time.sleep(0.1)

    def installed(self) -> str:
        return json.loads((self.runtime / "app/service.json").read_text())["version"]

    def state(self) -> dict:
        return json.loads((self.root / "follow-state.json").read_text())

    def record(self) -> dict:
        return json.loads((self.root / "follow-release.json").read_text())

    def log(self) -> str:
        return (self.root / "sync.log").read_text()

    def stop(self) -> None:
        for name in ("pid", "standby-pid"):
            pid = self.base / name
            if pid.exists():
                subprocess.run(["kill", "-9", pid.read_text()], capture_output=True)
