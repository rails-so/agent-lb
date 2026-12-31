"""Share the same baseline checks between measurement and offline reporting."""

import json
import math
from pathlib import Path


def number(value: object) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError("Expected a finite, nonnegative measurement")
    return value


def read_summary(path: Path) -> dict:
    if path.is_dir():
        path = path / "summary.json"
    result = json.loads(path.read_text(encoding="utf-8"))
    if result["schema"] != 1:
        raise ValueError(f"Unsupported benchmark schema in {path}")
    number(result["peak_rss_mib"])
    return result


def check_baseline(previous: dict, config: dict, source: dict) -> None:
    if previous["config"] != config:
        raise ValueError("Baseline must have the same scenario, workload and limits")
    if previous["source"]["benchmark_sha256"] != source["benchmark_sha256"]:
        raise ValueError("Baseline was measured with a different benchmark")


def compare(result: dict, previous: dict) -> dict:
    check_baseline(previous, result["config"], result["source"])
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


def measurements(path: Path, result: dict) -> list[tuple[float, float]]:
    points = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            time = number(row["elapsed_s"])
            if points and time < points[-1][0]:
                raise ValueError(f"Out-of-order measurements in {path}")
            points.append((time, number(row["rss_mib"])))
    if not points or len(points) != result["samples"] or max(rss for _, rss in points) != result["peak_rss_mib"]:
        raise ValueError(f"Sample count or peak RSS disagrees with summary in {path}")
    return points
