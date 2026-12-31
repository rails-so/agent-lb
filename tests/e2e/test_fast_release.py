from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts import ci_plan
from tests.e2e import shards
from tests.e2e.follow_support import Host

CHECKED_TREE = Path(__file__).resolve().parents[2] / "scripts/checked_tree.py"
MAIN, HEAD, TESTED, TREE, OTHER, BEFORE = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40, "f" * 40)
PULL = "2026-01-01T00:00:00Z"
RUN = "2026-01-01T00:05:00Z"
FILE = "contents/.github/workflows/ci.yml"
JOBS = (
    "Plan checks",
    "Repo guards",
    "Python lint, architecture, migrations & floor",
    "E2E 1/2",
    "E2E 2/2",
    "Build and test clean wheel install",
    "Frontend lint, typecheck & build",
    "CI passed",
)
GH = """#!{python}
import json, sys
from pathlib import Path
answers = json.loads(Path({answers!r}).read_text())
if sys.argv[1] == "run":
    print(json.dumps(answers["main"]))
    raise SystemExit
path = sys.argv[2].removeprefix("repos/{{owner}}/{{repo}}/")
path = path if path in answers else path.split("?")[0]
if path not in answers:
    raise SystemExit(1)
print(json.dumps(answers[path]))
"""


def commit(sha: str, tree: str) -> dict:
    return {"sha": sha, "tree": {"sha": tree}, "parents": [{"sha": BEFORE}]}


def answers(main: str = MAIN) -> dict:
    return {
        "main": [],
        f"git/commits/{main}": commit(main, TREE),
        f"git/commits/{HEAD}": commit(HEAD, TREE),
        f"git/commits/{TESTED}": commit(TESTED, TREE),
        f"commits/{main}/pulls": [
            {
                "number": 5,
                "created_at": PULL,
                "merged_at": "2026-01-01T00:10:00Z",
                "merge_commit_sha": main,
                "base": {"ref": "main", "repo": {"id": 1, "owner": {"login": "owner"}}},
                "head": {"ref": "change", "sha": HEAD, "repo": {"id": 1}},
            }
        ],
        "pulls": [{"number": 5}],
        f"commits/{HEAD}/pulls": [{"number": 5}],
        "issues/5/events": [{"event": "labeled"}, {"event": "merged"}],
        f"compare/{BEFORE}...{HEAD}": {"behind_by": 0, "merge_base_commit": {"sha": BEFORE}},
        f"{FILE}?ref={BEFORE}": {"sha": OTHER},
        f"{FILE}?ref={main}": {"sha": OTHER},
        "actions/workflows/ci.yml/runs": {
            "total_count": 1,
            "workflow_runs": [
                {
                    "id": 7,
                    "run_number": 7,
                    "path": ".github/workflows/ci.yml",
                    "event": "pull_request",
                    "head_sha": HEAD,
                    "head_branch": "change",
                    "created_at": RUN,
                    "head_repository": {"id": 1},
                    "repository": {"id": 1},
                    "status": "completed",
                    "conclusion": "success",
                    "display_title": f"CI {TESTED} A change",
                    "html_url": "https://example.invalid/runs/7",
                }
            ],
        },
        "actions/runs/7/jobs": {
            "total_count": len(JOBS),
            "jobs": [{"name": name, "conclusion": "success"} for name in JOBS],
        },
    }


def github(tools: Path, found: dict) -> None:
    tools.mkdir(exist_ok=True)
    (tools / "answers.json").write_text(json.dumps(found))
    gh = tools / "gh"
    gh.write_text(GH.format(python=sys.executable, answers=str(tools / "answers.json")))
    gh.chmod(0o755)


def proven(tools: Path, found: dict) -> bool:
    github(tools, found)
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(
        [sys.executable, str(CHECKED_TREE), MAIN], env=env, cwd=tools, capture_output=True, text=True, timeout=20
    )
    assert "Traceback" not in done.stderr
    return done.returncode == 0


def test_only_the_same_files_from_this_repository_count_as_checked(tmp_path: Path) -> None:
    good = answers()
    assert proven(tmp_path, good)
    run, jobs = "actions/workflows/ci.yml/runs", "actions/runs/7/jobs"

    def reject(change) -> None:
        found = copy.deepcopy(good)
        change(found)
        assert not proven(tmp_path, found)

    reject(lambda found: found.pop(run))
    reject(lambda found: found[f"git/commits/{HEAD}"]["tree"].update(sha=OTHER))
    reject(lambda found: found[f"git/commits/{TESTED}"]["tree"].update(sha=OTHER))
    reject(lambda found: found[f"commits/{MAIN}/pulls"][0]["head"].update(repo={"id": 2}))
    reject(lambda found: found[f"commits/{MAIN}/pulls"][0]["head"].update(repo=None))
    reject(lambda found: found[f"commits/{MAIN}/pulls"].clear())
    reject(lambda found: found[run]["workflow_runs"][0].update(head_repository={"id": 2}))
    reject(lambda found: found[run]["workflow_runs"][0].update(path=".github/workflows/other.yml"))
    reject(lambda found: found[run]["workflow_runs"][0].update(display_title=f"A change CI {TESTED} "))
    newer = {**good[run]["workflow_runs"][0], "id": 8, "run_number": 8, "conclusion": "failure"}
    reject(lambda found: found[run].update(total_count=2, workflow_runs=[*found[run]["workflow_runs"], newer]))
    for at in range(1, len(JOBS)):
        reject(lambda found, at=at: found[jobs]["jobs"][at].update(conclusion="skipped"))
    reject(lambda found: found[jobs]["jobs"].pop(4))
    reject(lambda found: found[jobs].update(total_count=101))


def test_a_run_against_another_base_cannot_stand_in_for_main(tmp_path: Path) -> None:
    good = answers()
    run = "actions/workflows/ci.yml/runs"
    changes = {
        "issues/5/events": [{"event": "base_ref_changed"}, {"event": "merged"}],
        "pulls": [{"number": 5}, {"number": 4}],
        f"commits/{HEAD}/pulls": [{"number": 5}, {"number": 4}],
        f"compare/{BEFORE}...{HEAD}": {"behind_by": 1, "merge_base_commit": {"sha": OTHER}},
        f"{FILE}?ref={MAIN}": {"sha": TREE},
    }
    for event in ("automatic_base_change_succeeded", "base_ref_force_pushed"):
        assert not proven(tmp_path, {**good, "issues/5/events": [{"event": event}]})
    assert not proven(tmp_path, {**good, "issues/5/events": [{"event": "labeled"}] * 100})
    for path, answer in changes.items():
        assert not proven(tmp_path, {**good, path: answer})
        assert not proven(tmp_path, {key: value for key, value in good.items() if key != path})
    for change in ({"head_branch": "other"}, {"created_at": "2025-12-31T00:00:00Z"}):
        runs = {"total_count": 1, "workflow_runs": [{**good[run]["workflow_runs"][0], **change}]}
        assert not proven(tmp_path, {**good, run: runs})
    failed_before = {**good[run]["workflow_runs"][0], "id": 6, "run_number": 6, "conclusion": "failure"}
    runs = {"total_count": 2, "workflow_runs": [*good[run]["workflow_runs"], failed_before]}
    assert not proven(tmp_path, {**good, run: runs})


def test_the_plan_runs_everything_unless_nothing_shipped_changed() -> None:
    def server_jobs(event: str, changed: list[str], base: str = MAIN, reused: str = "") -> set[str]:
        planned = ci_plan.plan(event, base, changed, reused)
        return {planned[name] for name in ci_plan.SERVER_JOBS}

    assert server_jobs("pull_request", ["docs/a.md", "news/1.bugfix", "AGENTS.md"]) == {"skip"}
    for path in ("README.md", "app/main.py", "frontend/a.ts", "deploy/x", ".github/workflows/ci.yml", "new-file"):
        assert server_jobs("pull_request", ["docs/a.md", path]) == {"run"}
    assert server_jobs("pull_request", ["docs/a.md"], base="") == {"run"}
    assert server_jobs("push", ["docs/a.md"]) == {"run"}
    assert server_jobs("push", ["app/main.py"], reused="https://example.invalid/runs/7") == {"skip"}
    menubar = ["clients/macos-menubar/a.swift"]
    assert ci_plan.plan("pull_request", MAIN, menubar, "")["macos_menubar"] == "run"


def test_every_test_lands_in_exactly_one_shard() -> None:
    measured = json.loads(shards.DURATIONS.read_text())
    names = [*measured, *(f"tests/e2e/test_new.py::test_{number}" for number in range(40))]
    parts = [shards.chosen(names, f"{index}/10") for index in range(1, 11)]
    assert sorted(name for part in parts for name in part) == sorted(names)
    loads = [sum(measured.get(name, shards.UNMEASURED_S) for name in part) for part in parts]
    assert max(loads) - min(loads) <= max(measured.values()) / 2
    with pytest.raises(ValueError):
        shards.chosen(names, "11/10")


@pytest.fixture
def host(tmp_path: Path) -> Iterator[Host]:
    host = Host(tmp_path)
    yield host
    host.stop()


def test_others_install_only_what_the_first_server_runs_healthily(host: Host) -> None:
    host.install("good")
    first = host.base / "first.json"
    host.env["AGENT_LB_FOLLOW_FIRST_CMD"] = f"cat {first}"
    rev = host.release("next")
    for record in (None, [], {"rev": MAIN, "status": "healthy"}, {"rev": rev, "status": "installing"}):
        if record is not None:
            first.write_text(json.dumps(record))
        assert host.follow("tick").returncode == 0
        assert host.running() == "good"
    assert "waits for the first server (installing)" in host.follow("status").stdout
    first.write_text(json.dumps({"rev": rev, "status": "failed"}))
    host.follow("tick")
    host.follow("tick")
    assert (host.running(), host.log().count("the first server is failed")) == ("good", 1)
    first.write_text(json.dumps({"rev": rev, "status": "healthy"}))
    host.follow("tick")
    assert host.running() == "next"


def test_new_commits_do_not_restart_the_wait_for_the_first_server(host: Host) -> None:
    host.install("good")
    host.env["AGENT_LB_FOLLOW_FIRST_CMD"] = "false"
    host.release("one")
    host.follow("tick")
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1500))
    host.change_state(behind_since=since)
    host.release("two")
    host.follow("tick")
    assert host.state()["behind_since"] == since
    assert "ALERT" not in host.log()
    early = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1900))
    host.change_state(behind_since=early)
    for version in ("three", "four"):
        host.release(version)
        host.follow("tick")
    assert host.log().count("the first server is unreadable") == 1
    assert "for 31m" in host.follow("status").stdout
    assert host.follow("check").returncode == 1
    host.env["AGENT_LB_FOLLOW_FIRST_CMD"] = f"cat {host.base / 'first.json'}"
    (host.base / "first.json").write_text(json.dumps({"rev": host.git("rev-parse", "HEAD"), "status": "x" * 5000}))
    host.follow("tick")
    assert host.state()["waiting_for_first"]["status"] == "unreadable"
    host.env.pop("AGENT_LB_FOLLOW_FIRST_CMD")
    host.follow("tick")
    assert host.running() == "four"
    assert "behind_since" not in host.state()


def test_a_pause_stops_everything_and_a_quick_look_sees_past_a_stale_mirror(host: Host) -> None:
    host.install("good")
    host.tool("mirror", "#!/bin/sh\nexit 0\n")
    host.env.update(AGENT_LB_REPO_MIRROR=str(host.base / "tools/mirror"), AGENT_LB_FOLLOW_SCAN_S="600")
    host.follow("tick")
    host.follow("tick")
    assert set(host.state()["stage_ms"]) == {"fetch", "tick"}
    origin = host.base / "origin.git"
    host.git("clone", "-q", "--bare", ".", str(origin))
    host.git("remote", "set-url", "origin", str(origin))
    host.release("next")
    host.git("push", "-q", "origin", "main")
    host.git("update-ref", "refs/remotes/origin/main", "HEAD~1")
    (host.base / "follow.pause").touch()
    host.follow("tick")
    assert (host.running(), host.state()["paused"]) == ("good", True)
    (host.base / "follow.pause").unlink()
    host.follow("tick")
    assert host.running() == "next"


def test_the_follower_accepts_a_proven_commit_before_the_main_run_ends(host: Host) -> None:
    host.install("good")
    del host.env["AGENT_LB_FOLLOW_CHECKED_REV"]
    rev = host.release("next")
    pending = {**answers(rev), "main": [{"headSha": rev, "status": "in_progress", "conclusion": ""}]}
    unproven = {**pending, f"git/commits/{HEAD}": commit(HEAD, OTHER)}
    github(host.base / "tools", unproven)
    host.follow("tick")
    assert host.running() == "good"
    broken = {**answers(rev), "main": [{"headSha": rev, "status": "completed", "conclusion": "failure"}]}
    github(host.base / "tools", broken)
    host.follow("tick")
    assert host.running() == "good"
    state = {key: value for key, value in host.state().items() if key != "check_retry_rev"}
    (host.root / "follow-state.json").write_text(json.dumps(state))
    github(host.base / "tools", pending)
    host.follow("tick")
    assert host.running() == "next"
