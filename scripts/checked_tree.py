from __future__ import annotations

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

MAIN = "main"
WORKFLOW = "ci.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW}"
REQUIRED = (
    "Repo guards",
    "Python lint, architecture, migrations & floor",
    "Build and test clean wheel install",
    "Frontend lint, typecheck & build",
    "CI passed",
)
SHARD = re.compile(r"E2E (\d+)/(\d+)")
TESTED = re.compile(r"CI ([0-9a-f]{40}) ")
SHA = re.compile(r"[0-9a-f]{40}")


class NotProven(RuntimeError):
    pass


def api(path: str, cwd: Path | None) -> object:
    done = subprocess.run(
        ["gh", "api", f"repos/{{owner}}/{{repo}}/{path}"], cwd=cwd, capture_output=True, text=True, timeout=15
    )
    if done.returncode:
        raise NotProven(f"GitHub did not answer for {path.split('?')[0]}")
    return json.loads(done.stdout)


def commit_of(sha: str, cwd: Path | None) -> dict:
    if not SHA.fullmatch(sha):
        raise NotProven("not a full commit hash")
    commit = api(f"git/commits/{sha}", cwd)
    if commit["sha"] != sha or not SHA.fullmatch(commit["tree"]["sha"]):
        raise NotProven("GitHub answered for another commit")
    return commit


def tree_of(sha: str, cwd: Path | None) -> str:
    return commit_of(sha, cwd)["tree"]["sha"]


def merged_pull(sha: str, cwd: Path | None) -> dict:
    pulls = [pull for pull in api(f"commits/{sha}/pulls", cwd) if pull["merge_commit_sha"] == sha]
    if len(pulls) != 1:
        raise NotProven("no single merged pull request")
    pull = pulls[0]
    if (
        not pull["merged_at"]
        or pull["base"]["ref"] != MAIN
        or not pull["head"]["repo"]
        or pull["head"]["repo"]["id"] != pull["base"]["repo"]["id"]
    ):
        raise NotProven("not a pull request into main from this repository")
    return pull


def require_only_main(pull: dict, cwd: Path | None) -> None:
    number, head = pull["number"], pull["head"]
    owner = pull["base"]["repo"]["owner"]["login"]
    branch = quote(f"{owner}:{head['ref']}", safe="")
    from_branch = api(f"pulls?state=all&head={branch}&per_page=100", cwd)
    with_head = api(f"commits/{head['sha']}/pulls?per_page=100", cwd)
    if [item["number"] for item in from_branch] != [number] or [item["number"] for item in with_head] != [number]:
        raise NotProven("another pull request shares the branch or its last commit")
    events = api(f"issues/{number}/events?per_page=100", cwd)
    if len(events) >= 100 or any("base" in event["event"] for event in events):
        raise NotProven("the pull request did not target main all along")


def require_same_workflow(before: str, sha: str, head: str, cwd: Path | None) -> None:
    compared = api(f"compare/{before}...{head}?per_page=1", cwd)
    if compared["behind_by"] != 0 or compared["merge_base_commit"]["sha"] != before:
        raise NotProven("the pull request did not hold the latest main")
    old, new = (api(f"contents/{WORKFLOW_PATH}?ref={ref}", cwd)["sha"] for ref in (before, sha))
    if not SHA.fullmatch(old) or old != new:
        raise NotProven("the pull request changed the workflow")


def latest_run(pull: dict, cwd: Path | None) -> dict:
    head = pull["head"]["sha"]
    found = api(f"actions/workflows/{WORKFLOW}/runs?head_sha={head}&event=pull_request&per_page=100", cwd)
    runs = found["workflow_runs"]
    if not runs or found["total_count"] != len(runs):
        raise NotProven("the pull request has no complete list of runs")
    for run in runs:
        if (
            run["path"] != WORKFLOW_PATH
            or run["event"] != "pull_request"
            or run["head_sha"] != head
            or run["head_branch"] != pull["head"]["ref"]
            or run["created_at"] < pull["created_at"]
            or run["head_repository"]["id"] != run["repository"]["id"]
            or (run["status"], run["conclusion"]) != ("completed", "success")
        ):
            raise NotProven("a run of this commit failed, is unfinished or belongs to something else")
    return max(runs, key=lambda item: item["run_number"])


def require_every_job(run: dict, cwd: Path | None) -> None:
    listed = api(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100", cwd)
    jobs = listed["jobs"]
    if listed["total_count"] != len(jobs) or len({job["name"] for job in jobs}) != len(jobs):
        raise NotProven("the job list is incomplete")
    results = {job["name"]: job["conclusion"] for job in jobs}
    missing = [name for name in REQUIRED if results.get(name) != "success"]
    shards = {name: SHARD.fullmatch(name) for name in results if name.startswith("E2E")}
    found = {(int(match[1]), int(match[2])) for name, match in shards.items() if match and results[name] == "success"}
    count = len(shards)
    if missing or not count or found != {(index, count) for index in range(1, count + 1)}:
        raise NotProven("the pull request run left out part of the checks")


def proof(sha: str, cwd: Path | None = None) -> str:
    try:
        commit = commit_of(sha, cwd)
        tree = commit["tree"]["sha"]
        pull = merged_pull(sha, cwd)
        head = pull["head"]["sha"]
        if tree_of(head, cwd) != tree:
            raise NotProven("the merged files differ from the pull request")
        run = latest_run(pull, cwd)
        tested = TESTED.match(run["display_title"])
        if not tested or tree_of(tested[1], cwd) != tree:
            raise NotProven("the run tested other files")
        with ThreadPoolExecutor() as pool:
            checks = [
                pool.submit(require_only_main, pull, cwd),
                pool.submit(require_same_workflow, commit["parents"][0]["sha"], sha, head, cwd),
                pool.submit(require_every_job, run, cwd),
            ]
        for check in checks:
            check.result()
        return str(run["html_url"])
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise NotProven(f"unreadable answer from GitHub ({type(exc).__name__})") from exc


def main() -> int:
    try:
        print(proof(sys.argv[1]))
        return 0
    except NotProven as exc:
        print(f"not proven: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
