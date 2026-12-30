from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.e2e.follow_support import Host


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
    fixed = host.install("fixed")
    assert host.record() == {**host.record(), "rev": fixed, "status": "healthy"}


def test_a_version_that_loses_its_database_goes_back(host: Host) -> None:
    host.install("good")
    host.release("bad", ready=False)
    assert host.follow("tick").returncode == 1
    assert host.running() == "good"
    assert "ready before the update" in host.record()["note"]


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


def test_an_unused_migration_does_not_stop_the_way_back(host: Host) -> None:
    host.install("good", migration="one", needs=["one"])
    host.release("bad", migration="two", dies_after=2)
    assert host.follow("tick").returncode == 1
    assert (host.running(), host.record()["status"]) == ("good", "failed")


def test_going_back_waits_for_running_answers(host: Host) -> None:
    host.install("good")
    host.release("bad", ready=False)
    (host.base / "service.py").write_text(
        (host.base / "service.py")
        .read_text()
        .replace("plan = json", 'Path(sys.argv[1]).parent.joinpath("answers").write_text("1")\nplan = json', 1)
    )
    assert host.follow("tick").returncode == 1
    assert (host.running(), host.installed()) == ("bad", "good")
    assert "starts once running answers finish" in host.log()
    assert host.follow("check").returncode == 1
    (host.base / "answers").write_text("0")
    host.follow("tick")
    assert host.running() == "good"
    assert "go_back_pending" not in host.state()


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


def test_a_broken_standby_leaves_the_running_version_alone(host: Host) -> None:
    with socket.socket() as sock:
        if sock.connect_ex(("127.0.0.1", 2459)) == 0:
            pytest.skip("the standby port is in use on this machine")
    host.env["AGENT_LB_FOLLOW_SYSTEMD_UNITS"] = "agent-lb"
    host.tool("systemd-run", "#!/bin/sh\nexit 1\n")
    host.install("good")
    pid = (host.base / "pid").read_text()
    host.tool("systemd-run", "#!/bin/sh\nexit 0\n")
    host.release("bad", crashes=True)
    assert host.follow("tick").returncode == 1
    assert (host.base / "pid").read_text() == pid and os.path.exists(f"/proc/{pid}")
    assert (host.running(), host.installed()) == ("good", "good")
    assert "never became healthy on the standby" in host.record()["note"]
