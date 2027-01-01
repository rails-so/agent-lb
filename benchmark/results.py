"""Share the same baseline checks between measurement and offline reporting."""

import json
from pathlib import Path


def read_summary(path: Path) -> dict:
    if path.is_dir():
        path = path / "summary.json"
    return json.loads(path.read_text(encoding="utf-8"))


def check_baseline(previous: dict, config: dict, source: dict) -> None:
    if previous["config"] != config:
        raise ValueError("Baseline must have the same scenario, workload and limits")
    if previous["source"]["benchmark_sha256"] != source["benchmark_sha256"]:
        raise ValueError("Baseline was measured with a different benchmark")


def compare(result: dict, previous: dict) -> dict:
    reasons = [key for key in ("python", "kernel", "outcomes") if result[key] != previous[key]]
    if previous["source"]["lock_sha256"] != result["source"]["lock_sha256"]:
        reasons.append("dependency lock")
    return {
        "matched_outcomes_and_runtime": not reasons,
        "differences": reasons,
        "revision": previous["source"]["revision"],
        "peak_rss_mib": previous["peak_rss_mib"],
        "peak_rss_delta_mib": None if reasons else round(result["peak_rss_mib"] - previous["peak_rss_mib"], 2),
    }


def measurements(path: Path) -> list[tuple[float, float]]:
    rows = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    return [(row["elapsed_s"], row["rss_mib"]) for row in rows]
