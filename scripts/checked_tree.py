from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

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


def tree_of(sha: str, cwd: Path | None) -> str:
    if not SHA.fullmatch(sha):
        raise NotProven("not a full commit hash")
    commit = api(f"git/commits/{sha}", cwd)
    if commit["sha"] != sha or not SHA.fullmatch(commit["tree"]["sha"]):
        raise NotProven("GitHub answered for another commit")
    return commit["tree"]["sha"]


def merged_head(sha: str, cwd: Path | None) -> str:
    heads = {
        pull["head"]["sha"]
        for pull in api(f"commits/{sha}/pulls", cwd)
        if pull["merged_at"]
        and pull["merge_commit_sha"] == sha
        and pull["base"]["ref"] == "main"
        and pull["head"]["repo"]
        and pull["head"]["repo"]["id"] == pull["base"]["repo"]["id"]
    }
    if len(heads) != 1:
        raise NotProven("no single merged pull request from this repository")
    return heads.pop()


def latest_run(head: str, cwd: Path | None) -> dict:
    runs = api(f"actions/workflows/{WORKFLOW}/runs?head_sha={head}&event=pull_request&per_page=100", cwd)
    if not runs["workflow_runs"]:
        raise NotProven("the pull request has no run")
    run = max(runs["workflow_runs"], key=lambda item: item["run_number"])
    if (
        run["path"] != WORKFLOW_PATH
        or run["event"] != "pull_request"
        or run["head_sha"] != head
        or run["head_repository"]["id"] != run["repository"]["id"]
        or (run["status"], run["conclusion"]) != ("completed", "success")
    ):
        raise NotProven("the latest pull request run is not a finished success from this repository")
    return run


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
        tree = tree_of(sha, cwd)
        head = merged_head(sha, cwd)
        if tree_of(head, cwd) != tree:
            raise NotProven("the merged files differ from the pull request")
        run = latest_run(head, cwd)
        tested = TESTED.match(run["display_title"])
        if not tested or tree_of(tested[1], cwd) != tree:
            raise NotProven("the run tested other files")
        require_every_job(run, cwd)
        return str(run["html_url"])
    except (KeyError, TypeError, AttributeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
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
