"""Load saved results and compare runs before and after a change."""

import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

RUNTIME = ("python", "kernel", "lock_sha256")
IGNORED = {"schema", "samples", "duration_s", "config", "source", "comparison"}


def summaries(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if (path / "summary.json").is_file():
        return [path / "summary.json"]
    jobs = sorted(
        path.glob("*/summary.json"),
        key=lambda file: (int(file.parent.name) if file.parent.name.isdecimal() else math.inf, file.parent.name),
    )
    if not jobs:
        raise ValueError(f"No completed jobs found in {path}")
    return jobs


def read_summary(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def read_baseline(path: Path) -> list[dict]:
    return [read_summary(file) for file in summaries(path)]


def matching(previous: list[dict], config: dict, sources: list[dict]) -> list[dict]:
    """Select the earlier runs of one job. Repeats of the same job are kept together."""
    matches = [result for result in previous if result["config"] == config]
    if not matches:
        raise ValueError("Baseline must have the same scenario, workload and limits")
    if len({source["benchmark_sha256"] for source in [*sources, *(result["source"] for result in matches)]}) > 1:
        raise ValueError("All compared runs must use the same benchmark")
    return matches


def metrics(value, name: str = "") -> dict[str, float]:
    """Flatten every number in a result, for example paused.queued_sse_bytes."""
    if isinstance(value, bool) or not isinstance(value, (dict, list, int, float)):
        return {}
    if isinstance(value, (int, float)):
        return {name: value}
    items = value.items() if isinstance(value, dict) else enumerate(value, 1)
    flat = {}
    for key, item in items:
        if name or key not in IGNORED:
            flat.update(metrics(item, f"{name}.{key}" if name else str(key)))
    return flat


def runtime(result: dict) -> tuple:
    values = {**result, **result["source"]}
    return tuple(values[key] for key in RUNTIME)


def spread(values: list[float]) -> dict[str, float]:
    return {"median": round(median(values), 2), "min": min(values), "max": max(values)}


def version(result: dict) -> str:
    """Name the revision and the app content, because a run can include uncommitted edits."""
    return f"{result['source']['revision'][:12]} (app {result['source']['app_config_sha256'][:8]})"


def compare(results: list[dict], previous: list[dict]) -> dict:
    """Compare repeated runs. Keep the range, because a leak that is a race may not reach the median.

    A counter that is absent on one side is zero.
    """
    sides = [[metrics(result) for result in runs] for runs in (previous, results)]
    names = dict.fromkeys(name for runs in sides for run in runs for name in run)
    rows = []
    for name in names:
        before, after = ([run.get(name, 0) for run in runs] for runs in sides)
        rows.append({"metric": name, "before": spread(before), "after": spread(after)})
    environments = {runtime(result) for result in [*previous, *results]}
    return {
        "scenario": results[0]["config"]["scenario"]["name"],
        "versions": [sorted({version(run) for run in runs}) for runs in (previous, results)],
        "runs": [len(previous), len(results)],
        "same_runtime": len(environments) == 1,
        "metrics": rows,
    }


def compare_all(results: list[dict], previous: list[dict]) -> list[dict]:
    jobs = defaultdict(list)
    for result in results:
        jobs[json.dumps(result["config"], sort_keys=True)].append(result)
    return [
        compare(runs, matching(previous, runs[0]["config"], [run["source"] for run in runs])) for runs in jobs.values()
    ]


def measurements(path: Path) -> list[tuple[float, float]]:
    rows = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    return [(row["elapsed_s"], row["rss_mib"]) for row in rows]
