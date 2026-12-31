from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

pytestmark = pytest.mark.e2e

_PROOF = "public-test-fixture-used-only-for-ingress-tests"
_FROM_ENV = "192.0.2.9"
_KEPT = "192.0.2.10"
_NEW = "192.0.2.20"
_DIRECT = "127.0.0.2"
_ADMITTED = {"/v1/models": 200, "/backend-api/codex/models": 200, "/v1beta/models": 503, "/api/pools/headroom": 200}


class Balancer:
    def __init__(self, origin: str, process: subprocess.Popen, allowed: Path, log: Path) -> None:
        self.origin, self.process, self.allowed, self.log = origin, process, allowed, log

    def status(self, client: str, path: str = "/v1/models", proof: str | None = None) -> int:
        headers = {"X-Forwarded-For": client}
        if proof is not None:
            headers["X-Agent-Lb-Ingress-Proof"] = proof
        return httpx.get(self.origin + path, headers=headers, timeout=10, trust_env=False).status_code

    def direct(self, claimed: str | None = None) -> int:
        headers = {"Host": "balancer.example.test", **({"X-Forwarded-For": claimed} if claimed else {})}
        with httpx.Client(transport=httpx.HTTPTransport(local_address=_DIRECT), timeout=10) as client:
            return client.get(f"{self.origin}/v1/models", headers=headers).status_code

    def websocket(self, client: str) -> int:
        url = self.origin.replace("http", "ws", 1) + "/v1/responses"
        try:
            with connect(url, additional_headers={"X-Forwarded-For": client}, proxy=None):
                return 101
        except InvalidStatus as refused:
            return refused.response.status_code

    def becomes(self, client: str, expected: int) -> None:
        deadline = time.monotonic() + 6
        while (self.direct() if client == _DIRECT else self.status(client)) != expected:
            assert time.monotonic() < deadline, f"{client} did not become {expected}: {self.log.read_text()}"
            time.sleep(0.1)
        assert self.process.poll() is None

    def logs(self, text: str) -> None:
        deadline = time.monotonic() + 6
        while text not in self.log.read_text():
            assert time.monotonic() < deadline, f"{text!r} not logged: {self.log.read_text()}"
            time.sleep(0.1)

    def command(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "AGENT_LB_PROXY_UNAUTHENTICATED_CLIENT_CIDRS_FILE": str(self.allowed)}
        return subprocess.run(
            [sys.executable, "-m", "app.cli", "allowed-clients", *args], env=env, capture_output=True, text=True
        )


def _write(path: Path, text: str, mode: int = 0o600) -> None:
    path.write_text(text)
    path.chmod(mode)


@contextmanager
def _balancer(home: Path, allowed: Path | None):
    proof, key, log_path = home / "proof", home / "fixture.key", home / "server.log"
    proof.write_text(_PROOF)
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    env = {
        **os.environ,
        "AGENT_LB_DATABASE_URL": f"sqlite+aiosqlite:///{home / 'fixture.db'}",
        "AGENT_LB_DATA_DIR": str(home),
        "AGENT_LB_STATE_DIR": str(home / "state"),
        "AGENT_LB_ENCRYPTION_KEY_FILE": str(key),
        "AGENT_LB_DASHBOARD_KEYLESS_PROXY_PROOF_FILE": str(proof),
        "AGENT_LB_FIREWALL_TRUST_PROXY_HEADERS": "true",
        "AGENT_LB_FIREWALL_TRUSTED_PROXY_CIDRS": "127.0.0.1/32",
        "AGENT_LB_PROXY_UNAUTHENTICATED_CLIENT_CIDRS": _FROM_ENV,
        "AGENT_LB_ACCOUNT_PULSE_ENABLED": "false",
        "AGENT_LB_USAGE_REFRESH_ENABLED": "false",
        "AGENT_LB_MODEL_REGISTRY_ENABLED": "false",
    }
    env.pop("AGENT_LB_PROXY_UNAUTHENTICATED_CLIENT_CIDRS_FILE", None)
    if allowed is not None:
        env["AGENT_LB_PROXY_UNAUTHENTICATED_CLIENT_CIDRS_FILE"] = str(allowed)
    with socket.socket() as listener, log_path.open("a") as log:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--fd", str(listener.fileno()), "--no-proxy-headers"],
            env=env,
            pass_fds=(listener.fileno(),),
            stdout=log,
            stderr=log,
        ) as server:
            try:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        if httpx.get(f"{origin}/health/ready", timeout=2, trust_env=False).is_success:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail(f"The balancer did not start: {log_path.read_text()}")
                yield Balancer(origin, server, allowed or home / "unset", log_path)
            finally:
                server.terminate()
                server.wait(timeout=20)


@pytest.fixture
def balancer(tmp_path):
    allowed = tmp_path / "allowed-clients"
    _write(allowed, f"# machines\n{_KEPT}  # first one\n")
    with _balancer(tmp_path, allowed) as running:
        yield running


def test_command_opens_and_closes_every_path_without_a_restart(balancer):
    pid = balancer.process.pid
    for path, admitted in _ADMITTED.items():
        assert balancer.status(_NEW, path) == 401, path
        assert balancer.status(_KEPT, path) == admitted, path
    assert (balancer.websocket(_NEW), balancer.websocket(_KEPT)) == (401, 101)
    assert balancer.direct() == 401

    added = balancer.command("add", _NEW)
    assert added.returncode == 0 and f"+{_NEW}" in added.stdout
    assert balancer.allowed.stat().st_mode & 0o777 == 0o600
    assert balancer.command("add", _DIRECT).returncode == 0
    balancer.becomes(_NEW, 200)
    balancer.becomes(_DIRECT, 200)
    for path, admitted in _ADMITTED.items():
        assert balancer.status(_NEW, path) == admitted, path
    for proof in (_PROOF, "wrong"):
        assert balancer.status(_NEW, proof=proof) == 200
        assert balancer.status("192.0.2.30", proof=proof) == 401
    assert balancer.websocket(_NEW) == 101
    assert balancer.command("list").stdout.split() == [_KEPT, _NEW, _DIRECT]

    removed = balancer.command("remove", _NEW)
    assert removed.returncode == 0 and f"-{_NEW}" in removed.stdout
    assert balancer.command("remove", _DIRECT).returncode == 0
    balancer.becomes(_NEW, 401)
    balancer.becomes(_DIRECT, 401)
    for path in _ADMITTED:
        assert balancer.status(_NEW, path) == 401, path
    assert balancer.websocket(_NEW) == 401
    assert balancer.direct(claimed=_KEPT) == 401
    assert balancer.status(_KEPT) == balancer.status(_FROM_ENV) == 200

    balancer.allowed.unlink()
    balancer.becomes(_KEPT, 401)
    assert balancer.status(_FROM_ENV) == 200
    assert balancer.process.pid == pid and balancer.process.poll() is None


_GOOD = f"{_KEPT}\n{_NEW}\n"
_BAD_ENTRIES = [
    (f"{_NEW}\nnot-an-address\n", 0o600, "line 2: not a valid address"),
    (f"{_NEW}\n0.0.0.0/0\n", 0o600, "line 2: too wide: /0"),
    (f"{_NEW}\n::/0\n", 0o600, "too wide: /0, the widest accepted here is /104"),
    (f"{_NEW}\n2001::/16\n", 0o600, "too wide: /16, the widest accepted here is /32"),
    (f"{_NEW}\n0.0.0.0/1\n128.0.0.0/1\n", 0o600, "too wide: /1,"),
    (f"{_NEW}\n::ffff:0:0/96\n", 0o600, "too wide: /96"),
    (f"{_NEW}\n192.0.2.77/8\n", 0o600, "must start at its network address"),
]
_BAD_FILES = [
    (f"{_NEW}\n192.0.2.1", 0o600, "cut off"),
    ("", 0o600, "empty or cut off"),
    (_GOOD, 0o620, "group or others can write"),
    (_GOOD, 0o602, "group or others can write"),
    (_GOOD, 0o000, "Permission denied"),
]


@pytest.mark.parametrize("cases", [_BAD_ENTRIES, _BAD_FILES], ids=["entries", "files"])
def test_a_refused_file_opens_nothing_and_keeps_the_last_good_list(balancer, cases):
    for text, mode, reason in cases:
        if mode == 0 and os.geteuid() == 0:
            continue
        balancer.log.write_text("")
        _write(balancer.allowed, text, mode)
        balancer.logs(reason)
        assert balancer.status(_KEPT) == balancer.status(_FROM_ENV) == 200, reason
        assert balancer.status(_NEW) == balancer.status("192.0.2.1") == 401, reason
        time.sleep(2.5)
        assert balancer.log.read_text().count("keeping the last good list") == 1, balancer.log.read_text()
        balancer.allowed.chmod(0o600)

    target = balancer.allowed.with_name("target")
    _write(target, _GOOD)
    balancer.allowed.unlink()
    balancer.allowed.symlink_to(target)
    balancer.logs("symbolic link")
    assert (balancer.status(_KEPT), balancer.status(_NEW)) == (200, 401)

    balancer.allowed.unlink()
    _write(balancer.allowed, _GOOD)
    balancer.becomes(_NEW, 200)


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a file owned by someone else")
def test_a_refused_file_at_start_allows_nothing(tmp_path):
    with _balancer(tmp_path, Path("/etc/passwd")) as running:
        running.logs("not owned by the user")
        assert (running.status(_KEPT), running.status(_FROM_ENV)) == (401, 200)


def test_without_the_setting_only_the_environment_list_applies(tmp_path):
    with _balancer(tmp_path, None) as running:
        assert (running.status(_KEPT), running.status(_FROM_ENV)) == (401, 200)
        assert "Allowed clients file" not in running.log.read_text()


def test_command_refuses_bad_input_and_a_bad_file(tmp_path):
    allowed = tmp_path / "allowed-clients"
    command = Balancer("", None, allowed, tmp_path / "unused").command
    for bad in ("nonsense", "0.0.0.0/0", "::/0", "192.0.2.77/8", "192.0.2.1\n192.0.2.2"):
        assert command("add", bad).returncode == 1, bad
        assert not allowed.exists()
    assert command("add", "192.0.2.0/24").returncode == 0
    assert command("add", _NEW).returncode == 0
    before = allowed.read_text()
    assert "already listed" in command("add", f"{_NEW}/32").stdout
    assert command("remove", "192.0.2.55").returncode == 1
    assert allowed.read_text() == before
    assert "still listed" in command("remove", _NEW).stderr
    assert command("remove", "192.0.2.0/24").returncode == 0
    assert command("list").stdout == "" and allowed.read_text().startswith("#")
    _write(allowed, f"{_KEPT}\n", 0o666)
    refused = command("add", _NEW)
    assert refused.returncode == 1 and "chmod 600" in refused.stderr
    assert allowed.read_text() == f"{_KEPT}\n"
    assert [entry.name for entry in tmp_path.iterdir()] == ["allowed-clients"]
