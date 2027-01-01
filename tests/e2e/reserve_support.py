from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus

REGULAR = "seat-regular"
RESERVE = "seat-reserve"
OPUS = "claude-opus-5-5"
FABLE = "claude-fable-5-2"
AGENT = "claude-cli/2.1.358 (external, t3-code, agent-sdk/0.3.321)"
DESKTOP = "claude-cli/2.1.355 (external, claude-desktop, agent-sdk/0.3.355)"
PROJECTS = "claude-cli/2.1.355 (external, local_projects, agent-sdk/0.3.355)"
CACHE_SECONDS = 5.5


class Upstream(BaseHTTPRequestHandler):
    served: list[str] = []
    release = threading.Event()
    refusing: set[str] = set()
    pages: Any = None

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self.pages.answer(self)

    def do_POST(self) -> None:
        if self.path.startswith("/api/frame/"):
            self.pages.answer(self)
            return
        asked = self.rfile.read(int(self.headers.get("content-length", "0")))
        self.served.append(self.headers["authorization"].removeprefix("Bearer token-"))
        if b"hold this" in asked:
            self.release.wait(20)
        if self.served[-1] in self.refusing:
            self.send_response(529)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        body = json.dumps(
            {
                "id": f"msg_{len(self.served)}",
                "type": "message",
                "role": "assistant",
                "model": OPUS,
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Balancer:
    def __init__(self, client: httpx.Client, db: sqlite3.Connection, home: Path) -> None:
        self.home = home
        self.client = client
        self.db = db

    def read(self, account: str, weekly: float, short: float | None = None, *, age_minutes: float = 0) -> None:
        now = datetime.now(timezone.utc)
        recorded = (now - timedelta(minutes=age_minutes)).replace(tzinfo=None)
        windows = [("secondary", weekly, now + timedelta(days=4), 10080)]
        self.db.execute("DELETE FROM usage_history WHERE account_id = ?", (account,))
        if short is not None:
            windows.append(("primary", short, now + timedelta(hours=3), 300))
        for window, used, reset, minutes in windows:
            self.db.execute(
                "INSERT INTO usage_history (account_id, provider, window, used_percent, recorded_at, reset_at,"
                " window_minutes) VALUES (?, 'anthropic', ?, ?, ?, ?, ?)",
                (account, window, used, recorded.isoformat(" "), int(reset.timestamp()), minutes),
            )

    def fable(self, account: str, used: float) -> None:
        now = datetime.now(timezone.utc)
        self.db.execute(
            "INSERT INTO additional_usage_history (account_id, quota_key, limit_name, metered_feature, window,"
            " used_percent, recorded_at, reset_at, window_minutes) VALUES (?, 'anthropic_fable_scoped_weekly',"
            " 'anthropic_fable_scoped_weekly', 'anthropic_messages', 'primary', ?, ?, ?, 10080)",
            (account, used, now.replace(tzinfo=None).isoformat(" "), int((now + timedelta(days=4)).timestamp())),
        )

    def limit(self, account: str, status: str, minutes: int) -> None:
        now = int(time.time())
        reset, blocked = (now + minutes * 60, now) if status != "active" else (None, None)
        self.db.execute(
            "UPDATE accounts SET status = ?, reset_at = ?, blocked_at = ? WHERE id = ?",
            (status, reset, blocked, account),
        )

    def out_of_use(self, hours: float) -> None:
        draft = self.home / "draft.json"
        draft.write_text(json.dumps({REGULAR: time.time() - hours * 3600}))
        draft.replace(self.home / "out-of-use.json")

    def settle(self) -> None:
        time.sleep(CACHE_SECONDS)

    def ask(
        self,
        useragent: str,
        *,
        session: str | None = None,
        model: str = OPUS,
        thread: dict | None = None,
        text: str = "hi",
    ):
        before = len(Upstream.served)
        body = {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": text}]}
        response = self.client.post(
            "/v1/messages",
            headers={"user-agent": useragent, "x-claude-code-session-id": session or str(uuid4())},
            json=body | ({"thread": thread} if thread else {}),
        )
        served = Upstream.served[before:]
        return response, served[-1] if served else None


@pytest.fixture(name="balancer")
def balancer_service(tmp_path):
    Upstream.served = []
    Upstream.release.clear()
    Upstream.refusing.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key_file = tmp_path / "key"
    encryptor = TokenEncryptor(key_file=key_file)
    env = {
        **os.environ,
        "AGENT_LB_DATA_DIR": str(tmp_path),
        "AGENT_LB_ENCRYPTION_KEY_FILE": str(key_file),
        "AGENT_LB_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'store.db'}",
        "AGENT_LB_ANTHROPIC_UPSTREAM_BASE_URL": f"http://127.0.0.1:{upstream.server_port}",
        "AGENT_LB_USAGE_REFRESH_ENABLED": "false",
        "AGENT_LB_ACCOUNT_PULSE_ENABLED": "false",
        "AGENT_LB_PROXY_UNAUTHENTICATED_HEADROOM_FLOOR_PERCENT": "0",
        "AGENT_LB_PROXY_UNAUTHENTICATED_ACCOUNT_CONCURRENCY_LIMIT": "1",
        "AGENT_LB_PROXY_UNAUTHENTICATED_RESPECT_TEAM_POOL_SHARE": "false",
        "AGENT_LB_POOL_RESERVE_FLOORS": f"{RESERVE}=20",
    }
    with (tmp_path / "agent-lb.log").open("w") as log:
        with subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], env=env, stdout=log, stderr=log
        ) as server:
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20, trust_env=False) as client:
                    for _ in range(300):
                        if server.poll() is not None:
                            pytest.fail((tmp_path / "agent-lb.log").read_text()[-3000:])
                        try:
                            if client.get("/health/ready").is_success:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail("Fixture service never became ready")
                    db = sqlite3.connect(tmp_path / "store.db", isolation_level=None, timeout=10)
                    for account in (REGULAR, RESERVE):
                        db.execute(
                            "INSERT INTO accounts (id, email, provider, plan_type, access_token_encrypted,"
                            " refresh_token_encrypted, last_refresh, status, access_expires_at)"
                            " VALUES (?, ?, 'anthropic', 'claude', ?, ?, ?, 'active', ?)",
                            (
                                account,
                                f"{account}@example.invalid",
                                encryptor.encrypt(f"token-{account}"),
                                encryptor.encrypt("refresh"),
                                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(" "),
                                (datetime.now(timezone.utc) + timedelta(days=1)).replace(tzinfo=None).isoformat(" "),
                            ),
                        )
                    yield Balancer(client, db, tmp_path)
                    db.close()
            finally:
                server.terminate()
                server.wait(timeout=30)
                upstream.shutdown()


def refused(response: httpx.Response, served: str | None) -> bool:
    return response.status_code == 429 and served is None


def claude_account(account_id: str) -> Account:
    return Account(
        id=account_id,
        email=f"{account_id}@example.invalid",
        provider="anthropic",
        plan_type="claude",
        access_token_encrypted=b"x",
        refresh_token_encrypted=b"x",
        last_refresh=datetime.now(timezone.utc).replace(tzinfo=None),
        status=AccountStatus.ACTIVE,
    )
