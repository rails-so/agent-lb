from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for(predicate: Callable[[], bool], *, timeout: float = 10.0, message: str = "condition timed out") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail(message)


class FakeOpenRouterCredits:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.responses: dict[str, tuple[int, dict]] = {}
        self.default_response: tuple[int, dict] = (200, {"data": {"total_credits": 50.0, "total_usage": 25.0}})
        self.requests: list[str] = []
        self.gate: threading.Event | None = None
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                gate = parent.gate
                if gate is not None:
                    gate.wait(timeout=10.0)
                token = self.headers.get("authorization", "").removeprefix("Bearer ")
                with parent.lock:
                    parent.requests.append(token)
                    status, payload = parent.responses.get(token, parent.default_response)
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self.url = f"http://127.0.0.1:{self.port}/api/v1/credits"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def set_balance(self, token: str, *, cap: float, spent: float) -> None:
        with self.lock:
            self.responses[token] = (200, {"data": {"total_credits": cap, "total_usage": spent}})

    def set_status(self, token: str, status: int, payload: dict | None = None) -> None:
        with self.lock:
            self.responses[token] = (status, payload or {"error": "upstream_error"})

    def count(self, token: str | None = None) -> int:
        with self.lock:
            if token is None:
                return len(self.requests)
            return sum(1 for item in self.requests if item == token)

    def clear_requests(self) -> None:
        with self.lock:
            self.requests.clear()

    def close(self) -> None:
        if self.gate is not None:
            self.gate.set()
        self._server.shutdown()
        self._server.server_close()


class FakeT3Delivery:
    def __init__(self, root: Path) -> None:
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.delivered_log = root / "t3-delivered.jsonl"
        self.attempts_log = root / "t3-attempts.jsonl"
        self.fail_file = root / "t3-fail-targets.json"
        self.set_failing([])
        script = self.bin_dir / "t3"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"delivered = Path({str(self.delivered_log)!r})\n"
            f"attempts = Path({str(self.attempts_log)!r})\n"
            f"fail_file = Path({str(self.fail_file)!r})\n"
            "args = sys.argv[1:]\n"
            "target = args[2] if len(args) >= 4 else ''\n"
            "message = args[3] if len(args) >= 4 else ''\n"
            "failing = set(json.loads(fail_file.read_text())) if fail_file.exists() else set()\n"
            "failed = '*' in failing or target in failing\n"
            "record = json.dumps({'target': target, 'message': message, 'failed': failed}) + '\\n'\n"
            "with attempts.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(record)\n"
            "if failed:\n"
            "    sys.stderr.write('simulated delivery failure\\n')\n"
            "    raise SystemExit(1)\n"
            "with delivered.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(record)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def set_failing(self, targets: list[str]) -> None:
        self.fail_file.write_text(json.dumps(targets), encoding="utf-8")

    def delivered(self) -> list[dict[str, object]]:
        if not self.delivered_log.exists():
            return []
        return [
            json.loads(line) for line in self.delivered_log.read_text(encoding="utf-8").splitlines() if line.strip()
        ]

    def attempts(self) -> list[dict[str, object]]:
        if not self.attempts_log.exists():
            return []
        return [json.loads(line) for line in self.attempts_log.read_text(encoding="utf-8").splitlines() if line.strip()]


class OpenRouterHarness:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.credits = FakeOpenRouterCredits()
        self.t3 = FakeT3Delivery(root)
        self.db_path = root / "store.db"
        self.key_file = root / "encryption.key"
        self.state_path = root / "openrouter-balance-alert-state.json"
        self.log_path = root / "agent-lb.log"

    def close(self) -> None:
        self.credits.close()

    @contextmanager
    def run_server(self, *, extra_env: dict[str, str] | None = None, enabled: bool | None = True):
        port = _free_port()
        env = {
            **os.environ,
            "HOME": str(self.root),
            "PATH": f"{self.t3.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "AGENT_LB_DATA_DIR": str(self.root),
            "AGENT_LB_ENCRYPTION_KEY_FILE": str(self.key_file),
            "AGENT_LB_DATABASE_URL": f"sqlite+aiosqlite:///{self.db_path}",
            "AGENT_LB_OPENROUTER_CREDITS_URL": self.credits.url,
            "AGENT_LB_OPENROUTER_BALANCE_ALERT_INTERVAL_SECONDS": "0.1",
            "AGENT_LB_OPENROUTER_BALANCE_ALERT_STATE_PATH": str(self.state_path),
            "AGENT_LB_USAGE_REFRESH_ENABLED": "false",
            "AGENT_LB_ACCOUNT_PULSE_ENABLED": "false",
            "AGENT_LB_QUOTA_WARNING_ALERT_ENABLED": "false",
            "AGENT_LB_STALE_AUTH_ALERT_ENABLED": "false",
            "AGENT_LB_MODEL_REGISTRY_ENABLED": "false",
            "AGENT_LB_HTTP_RESPONSES_SESSION_BRIDGE_ENABLED": "false",
            "AGENT_LB_QUOTA_PLANNER_SCHEDULER_ENABLED": "false",
            "AGENT_LB_ACCOUNTS_CACHE_WARMER_ENABLED": "false",
            "AGENT_LB_STICKY_SESSION_CLEANUP_ENABLED": "false",
            "AGENT_LB_RESET_CREDIT_AUTO_REDEEM_ENABLED": "false",
        }
        if enabled is not None:
            env["AGENT_LB_OPENROUTER_BALANCE_ALERT_ENABLED"] = "true" if enabled else "false"
        else:
            env.pop("AGENT_LB_OPENROUTER_BALANCE_ALERT_ENABLED", None)
        if extra_env:
            env.update(extra_env)
        with self.log_path.open("a", encoding="utf-8") as log:
            with subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)],
                env=env,
                stdout=log,
                stderr=log,
            ) as proc:
                try:
                    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False) as client:
                        wait_for(
                            lambda: _server_ready(proc, client, self.log_path),
                            timeout=20.0,
                            message="agent-lb server did not become ready",
                        )
                        yield client
                finally:
                    proc.terminate()
                    proc.wait(timeout=30)

    def import_openrouter(
        self,
        client: httpx.Client,
        *,
        api_key: str,
        alias: str,
        email: str,
        credits_balance: float = 50.0,
        credits_cap: float = 50.0,
        credits_spent: float = 0.0,
    ) -> str:
        response = client.post(
            "/api/accounts/import/api-key",
            json={
                "provider": "openrouter",
                "apiKey": api_key,
                "alias": alias,
                "email": email,
                "creditsBalance": credits_balance,
                "creditsCap": credits_cap,
                "creditsSpent": credits_spent,
            },
        )
        assert response.status_code == 200, response.text
        return str(response.json()["accountId"])

    def db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, isolation_level=None, timeout=10)

    def wait_polls(self, token: str, delta: int) -> None:
        target_count = self.credits.count(token) + delta
        wait_for(lambda: self.credits.count(token) >= target_count, timeout=8.0, message="expected more credit polls")


def _server_ready(proc: subprocess.Popen, client: httpx.Client, log_path: Path) -> bool:
    if proc.poll() is not None:
        pytest.fail(log_path.read_text(encoding="utf-8")[-3000:])
    try:
        return client.get("/health/ready").is_success
    except httpx.TransportError:
        return False
