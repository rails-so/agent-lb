"""Build one portable HTML report from saved Agent LB runs, without starting the service."""

import argparse
import json
import logging
import math
from collections import defaultdict
from html import escape
from pathlib import Path
from string import Template

from .results import compare_all, measurements, read_baseline, read_summary, summaries

MIB = 1024**2
LOG = logging.getLogger("benchmark")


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
    if name == "bodies":
        return f"{work['concurrency']} × {work['input_mib']:g} MiB per API and encoding"
    if name == "cancel":
        return f"{work['clients']} clients per API"
    if name == "idle":
        return f"{work['sessions']} sessions · {work['wait_s']} s without requests"
    return f"{work['sessions']} sessions per case · {work['rounds']} starts"


def outcome(result: dict) -> str:
    counts = result["outcomes"]
    completed = counts["completed"]
    total = completed + sum(counts.get(key, 0) for key in ("gave_up", "errors", "timeouts", "disconnected"))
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
    if name == "bodies":
        phases = ", ".join(
            f"{key.replace('_', ' ')} {value['peak_rss_mib']:,.1f}"
            for key, value in result["phases"].items()
            if key != "warmup"
        )
        return f"Peak worker RSS in MiB per case: {phases}."
    if name == "cancel":
        apis = [result[name] for name in ("codex", "chat", "claude")]
        soon, late = (sum(api[when]["open_sockets"] for api in apis) for when in ("soon", "late"))
        return (
            f"{soon} provider sockets were still open soon after the clients disconnected, and {late} later. "
            f"{sum(api['requests_after_disconnect'] for api in apis)} more requests reached the provider."
        )
    if name == "idle":
        return (
            f"{result['idle']['open_sockets']} expired sessions kept a provider socket. "
            f"The worker held {result['idle']['leases']} leases, including one for the active stream."
        )
    if name == "storage":
        final = result["after_cleanup"]
        return (
            f"After the last start, {sum(final['http_bridge_sessions'].values())} expired sessions, "
            f"{sum(final['http_bridge_session_aliases'].values())} aliases and "
            f"{sum(final['sticky_sessions'].values())} affinity records remained. "
            f"{final['dump_files']} diagnostic files used {final['dump_bytes'] / MIB:,.2f} MiB."
        )
    return (
        f"The provider received {result['provider']['received']} requests. "
        f"The last sample was taken after {result['config']['workload']['idle_s']:g} seconds of idle time."
    )


def value(side: dict) -> str:
    text = f"{side['median']:,.12g}"
    return text if side["min"] == side["max"] else f"{text} ({side['min']:,.12g} to {side['max']:,.12g})"


def change(row: dict) -> str:
    before, after = row["before"]["median"], row["after"]["median"]
    percent = f" ({(after - before) / before:+.0%})" if before else ""
    return f"{after - before:+,.12g}{percent}"


def comparison_panel(comparison: dict) -> str:
    """Show the metrics that changed. The saved comparison also lists the unchanged ones."""
    changed = [row for row in comparison["metrics"] if row["before"] != row["after"]]
    before, after = (", ".join(names) for names in comparison["versions"])
    runs = comparison["runs"]
    warning = "" if comparison["same_runtime"] else " Python, the kernel or the dependency lock differs."
    rows = "".join(
        f"<tr><th>{escape(row['metric'])}</th><td>{value(row['before'])}</td><td>{value(row['after'])}</td>"
        f"<td>{change(row)}</td></tr>"
        for row in changed
    )
    return f"""
    <article>
      <div class="heading"><strong>{escape(comparison["scenario"])}</strong></div>
      <p>Before is {escape(before)} ({runs[0]} runs). After is {escape(after)} ({runs[1]} runs). Values are medians, with the range in
      parentheses when repeats differ.
      {len(comparison["metrics"]) - len(changed)} metrics did not change.{warning}</p>
      <table><tr><th>Metric</th><td>Before</td><td>After</td><td>Change</td></tr>{rows}</table>
    </article>"""


def trace(points: list[tuple[float, float]], ceiling: float) -> str:
    duration = points[-1][0]
    step = math.ceil(len(points) / 600)
    shown = [max(points[i : i + step], key=lambda p: p[1]) for i in range(0, len(points), step)]
    coords = " ".join(
        f"{x * 600 / duration:.2f},{100 * (1 - y / ceiling):.2f}" for x, y in [points[0], *shown, points[-1]]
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
    more = escape(json.dumps(result, indent=2))
    return f"""
    <article id="run-{index}">
      <div class="heading"><strong>{index:02} &nbsp; {title}</strong><b>{result["peak_rss_mib"]:,.1f} MiB peak</b></div>
      <p>{note}</p>
      {trace(points, ceiling)}
      <div class="stats">
        <span>Completed <b>{outcome(result)}</b></span><span>Final RSS <b>{points[-1][1]:,.1f} MiB</b></span>
        <span>Peak sockets <b>{result["peak_sockets"]}</b></span>
        <span>Peak file descriptors <b>{result["peak_fds"]}</b></span>
      </div>
      <details><summary>Workload, outcomes and source</summary><pre>{more}</pre></details>
    </article>"""


def render(paths: list[Path], previous: list[dict] | None) -> str:
    rows = []
    groups = defaultdict(list)
    for i, path in enumerate(paths, 1):
        result = read_summary(path)
        name = result["config"]["scenario"]["name"].replace("_", " ").capitalize()
        points = measurements(path.with_name("measurements.jsonl"))
        groups[name].append((i, result, points))
        rows.append((i, name, result))
    peak = max(r["peak_rss_mib"] for _, _, r in rows)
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
    if previous:
        comparisons = compare_all([result for _, _, result in rows], previous)
        panels["Comparison"] = "<h2>Before and after</h2>" + "".join(map(comparison_panel, comparisons))
    if len(rows) > 1:
        panels["Overview"] = f"""
        <h2>Completed requests and peak memory</h2>
        <p>Select a run to see its timeline. Completion counts include timeout and disconnect cases in the total.</p>
        <div class="row labels"><span>Workload</span><span>Finished</span><span>Worker RSS (MiB)</span></div>
        {"".join(overview)}"""
    for name, group in groups.items():
        ceiling = math.ceil(max(r["peak_rss_mib"] for _, r, _ in group) / 100) * 100
        panels[name] = f"<h2>{name}</h2><p>Worker RSS in MiB over elapsed time</p>" + "".join(
            card(index, result, points, ceiling) for index, result, points in group
        )
    navigation = "".join(f'<button type="button" data-tab="{name}">{name}</button>' for name in panels)
    sections = "".join(f'<section data-panel="{name}">{body}</section>' for name, body in panels.items())
    template = Template(Path(__file__).with_name("report.template.html").read_text(encoding="utf-8"))
    return template.substitute(count=len(rows), navigation=navigation if len(panels) > 1 else "", sections=sections)


def write_report(inputs: list[Path], output: Path, baseline: Path | None = None) -> None:
    paths = [file for path in inputs for file in summaries(path)]
    output.write_text(render(paths, read_baseline(baseline) if baseline else None), encoding="utf-8")


def announce_report(output: Path) -> None:
    LOG.info("Open the report: %s", output.resolve().as_uri())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="+", help="Run directory, summary file or sweep directory")
    parser.add_argument("--output", "-o", type=Path, required=True, help="Write or replace this HTML file")
    parser.add_argument("--baseline", type=Path, help="Compare to an earlier run, summary or sweep")
    args = parser.parse_args()
    write_report(args.runs, args.output, args.baseline)
    announce_report(args.output)


if __name__ == "__main__":
    main()
