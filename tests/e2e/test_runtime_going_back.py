from __future__ import annotations

import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.e2e.follow_support import STANDBY, Host, free_port

FRONT = Path(__file__).resolve().parents[2] / "scripts/agent-lb-front.mjs"


@pytest.fixture
def host(tmp_path: Path) -> Iterator[Host]:
    host = Host(tmp_path)
    yield host
    host.stop()


def test_a_version_that_starts_and_then_dies_goes_back(host: Host) -> None:
    good = host.install("good", migration="one")
    assert host.record()["status"] == "healthy"
    bad = host.release("bad", dies_after=2)
    assert host.follow("tick").returncode == 1
    assert (host.running(), host.installed()) == ("good", "good")
    assert host.record()["rev"] == bad and host.record()["status"] == "failed"
    assert host.state()["deployed"] == good
    assert "the old version is running again" in host.log()
    assert host.follow("check").returncode == 1
    host.follow("tick")
    assert host.running() == "good"
    assert host.record()["status"] == "failed"


def test_later_versions_wait_after_a_way_back(host: Host) -> None:
    host.install("good")
    bad = host.release("bad", dies_after=2)
    host.follow("tick")
    for version in ("still-bad", "worse"):
        host.release(version, dies_after=2)
        assert host.follow("tick").returncode == 0
        assert (host.running(), host.record()["rev"]) == ("good", bad)
    assert host.log().count("was put back") == 1
    assert "the next one waits until" in host.follow("status").stdout
    first = host.state()["went_back"]
    assert 1700 < first["until"] - time.time() <= 1800
    host.end_rest()
    assert host.follow("tick").returncode == 1
    assert host.running() == "good"
    assert host.state()["went_back"]["until"] - time.time() > 3400
    host.env["AGENT_LB_FOLLOW_WATCH_S"] = "0"
    fixed = host.release("fixed")
    host.follow("tick")
    assert host.running() == "good"
    assert host.follow("tick", "--force").returncode == 0
    assert host.running() == "fixed"
    assert "went_back" not in host.state()
    assert host.record() == {**host.record(), "rev": fixed, "status": "healthy"}


def test_a_version_that_loses_its_database_goes_back(host: Host) -> None:
    host.install("good")
    host.release("bad", ready=False)
    assert host.follow("tick").returncode == 1
    assert host.running() == "good"
    assert "ready before the update" in host.record()["note"]


def test_a_database_that_is_away_does_not_blame_the_new_version(host: Host) -> None:
    host.install("good")
    rev = host.release("next")
    away = host.base / "database-away"
    blip = threading.Timer(12, away.unlink)
    (host.base / "service.py").write_text(
        host.service.replace(
            "plan = json", 'Path(sys.argv[1]).parent.joinpath("database-away").touch()\nplan = json', 1
        )
    )
    blip.start()
    assert host.follow("tick").returncode == 0
    blip.join()
    assert host.running() == "next"
    assert host.record() == {**host.record(), "rev": rev, "status": "healthy"}


def test_a_database_that_stays_away_holds_the_others_until_it_is_back(host: Host) -> None:
    host.install("good")
    host.env["AGENT_LB_FOLLOW_WATCH_S"] = "1"
    host.release("next")
    (host.base / "service.py").write_text(
        host.service.replace(
            "plan = json", 'Path(sys.argv[1]).parent.joinpath("database-away").touch()\nplan = json', 1
        )
    )
    assert host.follow("tick").returncode == 1
    assert (host.running(), host.record()["status"]) == ("next", "installing")
    assert "the database cannot be read" in host.log()
    (host.base / "database-away").unlink()
    assert host.follow("tick").returncode == 0
    assert (host.running(), host.record()["status"]) == ("next", "healthy")


def test_a_moved_database_stops_the_way_back(host: Host) -> None:
    host.install("good", migration="one", needs=["one"])
    bad = host.release("bad", migration="two", migrates_to="two", dies_after=2)
    assert host.follow("tick").returncode == 1
    assert host.installed() == "bad"
    assert host.record()["status"] == "stopped"
    assert "database already moved" in host.log()
    assert host.follow("check").returncode == 1
    host.follow("tick")
    assert host.record()["rev"] == bad and host.record()["status"] == "stopped"
    host.install("fixed", needs=["one", "two"])
    assert host.record()["status"] == "healthy"


def test_a_stopped_version_is_never_called_healthy_unchecked(host: Host) -> None:
    host.install("good", migration="one", needs=["one"])
    record = host.root / "follow-release.json"
    record.unlink()
    host.follow("tick")
    assert host.record() == {**host.record(), "status": "healthy", "note": "confirmed by a watch"}
    host.release("bad", migration="two", migrates_to="two", dies_after=2)
    host.follow("tick")
    assert host.record()["status"] == "stopped"
    record.unlink()
    host.follow("tick")
    assert host.record()["status"] == "stopped"
    (host.src / "README.md").write_text("docs")
    rev = host.release("bad", migrates_to="two", dies_after=2)
    host.follow("tick")
    assert (host.record()["rev"], host.record()["status"]) == (rev, "stopped")


def test_a_probe_that_cannot_run_is_not_a_missing_database(host: Host) -> None:
    host.install("good")
    (host.base / "probe-broken").touch()
    bad = host.release("bad", ready=False)
    assert host.follow("tick").returncode == 1
    assert (host.running(), host.record()["status"]) == ("good", "failed")
    assert "could not run to check the database" in host.log()
    assert host.state()["attempts"][bad]["count"] == 1


def test_an_unused_migration_does_not_stop_the_way_back(host: Host) -> None:
    host.install("good", migration="one", needs=["one"])
    host.release("bad", migration="two", dies_after=2)
    assert host.follow("tick").returncode == 1
    assert (host.running(), host.record()["status"]) == ("good", "failed")


def pending(host: Host) -> None:
    host.install("good", migration="one", needs=["one"])
    host.release("bad", ready=False)
    (host.base / "service.py").write_text(
        host.service.replace(
            "plan = json", 'Path(sys.argv[1]).parent.joinpath("answers").write_text("1")\nplan = json', 1
        )
    )
    assert host.follow("tick").returncode == 1
    assert (host.running(), host.installed()) == ("bad", "good")
    assert "starts once running answers finish" in host.log()
    assert host.follow("check").returncode == 1
    (host.base / "answers").write_text("0")


def test_going_back_waits_for_running_answers(host: Host) -> None:
    pending(host)
    host.follow("tick")
    assert host.running() == "good"
    assert "go_back_pending" not in host.state()


def test_a_pause_lets_a_pending_way_back_finish(host: Host) -> None:
    pending(host)
    (host.base / "follow.pause").touch()
    host.release("next")
    host.follow("tick")
    assert (host.running(), host.state()["paused"]) == ("good", True)
    host.end_rest()
    host.follow("tick")
    assert host.running() == "good"


def test_a_database_that_moves_late_stops_a_pending_way_back(host: Host) -> None:
    pending(host)
    (host.base / "database").write_text("two")
    host.follow("tick")
    assert (host.running(), host.record()["status"]) == ("bad", "stopped")
    assert "NOT started, because the database moved" in host.log()
    host.install("fixed", needs=["one", "two"])


def test_running_answers_hold_a_host_without_a_standby(host: Host) -> None:
    host.install("good")
    (host.base / "answers").write_text("1")
    host.release("next")
    assert host.follow("tick").returncode == 0
    assert (host.running(), host.state()["restart_wait_reason"]) == ("good", "answers running")
    (host.base / "answers").write_text("0")
    host.follow("tick")
    assert host.running() == "next"


def test_an_interrupted_update_is_not_reported_as_healthy(host: Host) -> None:
    host.install("good")
    rev = host.release("next")
    host.follow("tick")
    record = {**host.record(), "rev": rev, "status": "installing", "at": "2099-01-01T00:00:00Z"}
    (host.root / "follow-release.json").write_text(json.dumps(record))
    host.follow("tick")
    assert host.record()["status"] == "stopped"
    assert "still runs the old version" in host.log()


@pytest.fixture
def primary(host: Host) -> Host:
    with socket.socket() as sock:
        if sock.connect_ex(("127.0.0.1", 2459)) == 0:
            pytest.skip("the standby port is in use on this machine")
    host.env["AGENT_LB_FOLLOW_SYSTEMD_UNITS"] = "agent-lb"
    host.tool("systemd-run", "#!/bin/sh\nexit 1\n")
    host.install("good")
    return host


def test_a_broken_standby_leaves_the_running_version_alone(primary: Host) -> None:
    pid = (primary.base / "pid").read_text()
    primary.tool("systemd-run", "#!/bin/sh\nexit 0\n")
    primary.release("bad", crashes=True)
    assert primary.follow("tick").returncode == 1
    assert (primary.base / "pid").read_text() == pid and os.path.exists(f"/proc/{pid}")
    assert (primary.running(), primary.installed()) == ("good", "good")
    assert "never became healthy on the standby" in primary.record()["note"]


def test_the_front_answers_through_a_switch_and_the_way_back(primary: Host) -> None:
    listen, state = free_port(), primary.base / "state"
    state.mkdir()
    primary.tool("systemd-run", STANDBY.format(python=sys.executable, base=str(primary.base)))
    env = {
        **os.environ,
        "AGENT_LB_FRONT_LISTEN_PORT": str(listen),
        "AGENT_LB_FRONT_UPSTREAM_PORTS": f"{primary.port},2459",
        "AGENT_LB_FRONT_PREFERRED_FILE": str(state / "preferred"),
        "AGENT_LB_FRONT_STATE_FILE": str(state / "front.json"),
    }
    seen, failures, done = [], [], threading.Event()

    def client() -> None:
        while not done.wait(0.1):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{listen}/health", timeout=20) as resp:
                    seen.append(json.load(resp)["version"])
            except (OSError, ValueError) as exc:
                failures.append(repr(exc))

    with subprocess.Popen(["node", str(FRONT)], env=env, stdout=subprocess.DEVNULL) as front:
        try:
            primary.wait_for(listen)
            caller = threading.Thread(target=client)
            caller.start()
            primary.release("next")
            assert primary.follow("tick").returncode == 0, primary.log()
            primary.release("bad", ready=False)
            assert primary.follow("tick").returncode == 1
            assert primary.running() == "next"
            done.set()
            caller.join()
        finally:
            done.set()
            front.terminate()
    assert failures == []
    assert [version for version, _ in itertools.groupby(seen)] == ["good", "next", "bad", "next"]
    assert json.loads((state / "front.json").read_text())["preferred"] == primary.port
