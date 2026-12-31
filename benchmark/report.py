"""Build one portable HTML report from saved Agent LB runs, without starting the service."""

import argparse
import json
import logging
import math
from collections import defaultdict
from html import escape
from pathlib import Path
from string import Template
from tempfile import NamedTemporaryFile

from .results import compare, measurements, number, read_summary
from .settings import validate

MIB = 1024**2
LOG = logging.getLogger("benchmark")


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


def label(result: dict) -> str:
    scenario = result["config"]["scenario"]
    work = result["config"]["workload"]
    name = scenario["name"]
    if name in {"memory", "smoke"}:
        unit = "burst" if work["bursts"] == 1 else "bursts"
        return f"{work['concurrency']} × {work['input_mib']:g} MiB · {work['bursts']} {unit}"
    if name == "retries":
        attempts = "no retries" if work["attempts"] == 1 else f"{work['attempts']} attempts max"
        return f"{scenario['initial_handshake_s']:g} s initial · {attempts}"
    if name == "failover":
        return "Client disconnects" if work["disconnect"] else "Client stays connected"
    if name == "slow_reader":
        return f"{work['pause_s']:g} s pause"
    return f"{work['sessions']} sessions per case"


def outcome(result: dict) -> str:
    counts = result["outcomes"]
    completed = number(counts["completed"])
    total = completed + sum(number(counts.get(key, 0)) for key in ("gave_up", "errors", "timeouts", "disconnected"))
    return f"{completed:,} / {total:,}"


def observation(result: dict) -> str:
    name = result["config"]["scenario"]["name"]
    if name == "retries":
        p = result["provider"]
        return (
            f"{p['received']} requests reached the provider, including {p['received_after_all_clients_closed']} "
            f"after all clients closed. Up to {p['peak_pending_handshakes']} handshakes were outstanding."
        )
    if name == "failover":
        return (
            f"{result['replacements_alive_after_prune']} replacement sockets answered a ping after idle cleanup. "
            f"The worker held {result['after_peers_close']['leases']} leases after the peers closed."
        )
    if name == "slow_reader":
        return (
            f"The queue held {result['paused']['queued_sse_bytes'] / MIB:,.2f} MiB during the pause and "
            f"{result['drained']['queued_sse_bytes']:,} bytes after the client read {result['outcomes']['frames']:,} frames."
        )
    if name == "storage":
        return (
            f"{result['outcomes']['timeouts']} timeouts left {result['payloads']} dumps and "
            f"{result['metadata_files']} metadata files totaling {result['dump_bytes'] / MIB:,.2f} MiB. "
            f"The purge removed {result['purged_bridge']} bridge sessions."
        )
    return (
        f"The provider received {result['provider']['received']} requests. "
        f"The last sample was taken after {result['config']['workload']['idle_s']:g} seconds of idle time."
    )


def baseline_text(baseline: dict) -> str:
    if not baseline["matched_outcomes_and_runtime"]:
        reasons = ", ".join(baseline.get("differences", ())) or "runtime or outcomes"
        return f"Peak RSS comparison withheld. Differences in {reasons}."
    delta = baseline["peak_rss_delta_mib"]
    prior = baseline.get("peak_rss_mib")
    suffix = "" if prior is None else f" from {prior:,.2f} MiB ({baseline['revision'][:8]})"
    return f"Peak RSS change {delta:+,.2f} MiB{suffix}."


def trace(points: list[tuple[float, float]], ceiling: float) -> str:
    duration = points[-1][0]
    step = max(1, math.ceil(len(points) / 600))
    shown = [max(points[i : i + step], key=lambda p: p[1]) for i in range(0, len(points), step)]
    coords = " ".join(
        f"{x * 600 / (duration or 1):.2f},{100 * (1 - y / ceiling):.2f}" for x, y in [points[0], *shown, points[-1]]
    )
    return f"""
    <svg viewBox="-54 -10 661 138" role="img" aria-label="Sampled worker RSS in MiB over time">
      <path d="M0 0H600 M0 50H600 M0 100H600" stroke="currentColor" opacity=".18"/>
      <polygon points="0,100 {coords} 600,100" fill="var(--accent)" opacity=".1"/>
      <polyline points="{coords}" fill="none" stroke="var(--accent)" stroke-width="2" vector-effect="non-scaling-stroke"/>
      <g fill="currentColor" font-size="13" text-anchor="end">
        <text x="-8" y="5">{ceiling:,.0f}</text><text x="-8" y="55">{ceiling / 2:,.0f}</text>
        <text x="-8" y="104">0</text><text x="20" y="120">0 s</text><text x="600" y="120">{duration:,.1f} s</text>
      </g>
    </svg>"""


def card(index: int, result: dict, points: list, ceiling: float) -> str:
    title = escape(label(result))
    note = escape(observation(result))
    baseline = escape(baseline_text(result["baseline"])) if "baseline" in result else ""
    more = escape(json.dumps(result, indent=2))
    return f"""
    <article id="run-{index}">
      <div class="heading"><strong>{index:02} &nbsp; {title}</strong><b>{result["peak_rss_mib"]:,.1f} MiB peak</b></div>
      <p>{note}</p>
      {trace(points, ceiling)}
      <div class="stats">
        <span>Completed <b>{outcome(result)}</b></span><span>Final RSS <b>{points[-1][1]:,.1f} MiB</b></span>
        <span>Peak sockets <b>{number(result["peak_sockets"])}</b></span>
        <span>Peak file descriptors <b>{number(result["peak_fds"])}</b></span>
      </div>
      {f'<p class="comparison">{baseline}</p>' if baseline else ""}
      <details><summary>Workload, outcomes and source</summary><pre>{more}</pre></details>
    </article>"""


def render(paths: list[Path], previous: dict | None) -> str:
    rows = []
    groups = defaultdict(list)
    for i, path in enumerate(paths, 1):
        result = read_summary(path)
        validate(result["config"])
        if previous:
            result["baseline"] = compare(result, previous)
        name = result["config"]["scenario"]["name"].replace("_", " ").capitalize()
        points = measurements(path.with_name("measurements.jsonl"), result)
        groups[name].append((i, result, points))
        rows.append((i, name, result))
    peak = max(r["peak_rss_mib"] for _, _, r in rows) or 1
    overview = []
    for index, name, result in rows:
        ratio = result["peak_rss_mib"] * 100 / peak
        marker = "warn" if result["outcomes"].get("gave_up") or result["outcomes"].get("errors") else ""
        overview.append(f"""
          <button type="button" class="row" data-run="{index}" data-group="{name}">
            <span><strong>{index:02} &nbsp; {name}</strong><small>{escape(label(result))}</small></span>
            <b>{outcome(result)}</b>
            <span class="bar {marker}"><span><i style="width:{ratio:.2f}%"></i></span>
            <b>{result["peak_rss_mib"]:,.1f}</b></span>
          </button>""")
    panels = {}
    if len(rows) > 1:
        panels["Overview"] = f"""
        <h2>Completed requests and peak memory</h2>
        <p>Select a run to see its timeline. Completion counts include timeout and disconnect cases in the total.</p>
        <div class="row labels"><span>Workload</span><span>Finished</span><span>Worker RSS (MiB)</span></div>
        {"".join(overview)}"""
    for name, group in groups.items():
        ceiling = max(1, math.ceil(max(r["peak_rss_mib"] for _, r, _ in group) / 100)) * 100
        panels[name] = f"<h2>{name}</h2><p>Worker RSS in MiB over elapsed time</p>" + "".join(
            card(index, result, points, ceiling) for index, result, points in group
        )
    navigation = "".join(f'<button type="button" data-tab="{name}">{name}</button>' for name in panels)
    sections = "".join(f'<section data-panel="{name}">{body}</section>' for name, body in panels.items())
    template = Template(Path(__file__).with_name("report.template.html").read_text(encoding="utf-8"))
    return template.substitute(count=len(rows), navigation=navigation if len(rows) > 1 else "", sections=sections)


def write_report(inputs: list[Path], output: Path, baseline: Path | None = None) -> None:
    if (
        output.suffix.lower() != ".html"
        or output.resolve() == Path(__file__).with_name("report.template.html").resolve()
    ):
        raise ValueError("Choose an .html output file")
    paths = [file for path in inputs for file in summaries(path)]
    if baseline is not None and len(paths) != 1:
        raise ValueError("Compare one run at a time against a baseline")
    document = render(paths, read_summary(baseline) if baseline else None)
    with NamedTemporaryFile("w", encoding="utf-8", dir=output.parent, delete_on_close=False) as temp:
        temp.write(document)
        temp.close()
        Path(temp.name).replace(output)


def announce_report(output: Path) -> None:
    LOG.info("Open the report: %s", output.resolve().as_uri())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="+", help="Run directory, summary file or sweep directory")
    parser.add_argument("--output", "-o", type=Path, required=True, help="Write or replace this HTML file")
    parser.add_argument("--baseline", type=Path, help="Compare a single run to a prior run or summary")
    args = parser.parse_args()
    try:
        write_report(args.runs, args.output, args.baseline)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        parser.error(f"Cannot render report. {exc}")
    announce_report(args.output)


if __name__ == "__main__":
    main()
