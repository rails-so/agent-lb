"""Opt-in CLI tests for a Linux host with a delegated systemd user manager."""

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml


def invoke(*args: str, check: bool = True):
    return subprocess.run(
        [sys.executable, "-m", "benchmark", *args],
        cwd=Path(__file__).resolve().parents[2],
        text=True,
        capture_output=True,
        timeout=120,
        check=check,
    )


def report(*args, check=True):
    return subprocess.run(
        [sys.executable, "-S", "-m", "benchmark.report", *args],
        cwd=Path(__file__).resolve().parents[2],
        text=True,
        capture_output=True,
        timeout=15,
        check=check,
    )


def test_checkout_lock_contention_reports_reason(tmp_path):
    root = Path(__file__).resolve().parents[2]
    lock = root / ".local/benchmarks/.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = invoke("scenario=smoke", f"hydra.run.dir={tmp_path}", check=False)
    assert result.returncode != 0
    assert "Another benchmark is already running in this checkout" in result.stderr
    assert str(lock) in result.stderr


@pytest.mark.parametrize("name", sorted(path.stem for path in (Path(__file__).parents[1] / "conf/scenario").glob("*")))
def test_hydra_profiles(name: str):
    output = invoke("--cfg", "job", "--resolve", f"scenario={name}").stdout
    cfg = yaml.safe_load(output)
    assert cfg["scenario"]["name"] == name
    assert cfg["workload"]
    assert cfg["environment"]["worker_mib"] == 1536


@pytest.mark.parametrize(
    "override, message",
    [
        ("workload.concurrency=0", "workload.concurrency must be between 1 and 32"),
        ("workload.concurrency=many", "could not be converted to Integer"),
        ("workload.concurrency=null", "is not Optional"),
        ("workload=bodies workload.apis=[codex,unknown]", "Invalid value 'unknown'"),
        ("workload.remote=x", "Key 'remote' not in 'BurstWorkload'"),
    ],
)
def test_invalid_config_never_launches(tmp_path, override, message):
    result = invoke(*override.split(), f"hydra.run.dir={tmp_path}", check=False)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Starting smoke" not in result.stdout
    assert not (tmp_path / "summary.json").exists()


@pytest.mark.parametrize("victim", ["benchmark", "systemd-run"])
def test_termination_cleans_up_the_service(tmp_path, victim):
    process = subprocess.Popen(
        [sys.executable, "-m", "benchmark", "scenario=memory", f"hydra.run.dir={tmp_path}"],
        cwd=Path(__file__).resolve().parents[2],
    )
    children = Path(f"/proc/{process.pid}/task/{process.pid}/children")
    try:
        deadline = time.monotonic() + 20
        while True:
            assert process.poll() is None and time.monotonic() < deadline
            for pid in children.read_text().split():
                try:
                    args = Path(f"/proc/{pid}/cmdline").read_text().split("\0")
                except FileNotFoundError:
                    continue
                if "benchmark.driver" in args:
                    root = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--working-directory=")))
                    break
            else:
                time.sleep(0.1)
                continue
            if (root / "state/server.log").exists():
                break
            time.sleep(0.1)
    finally:
        if process.poll() is None:
            if victim == "systemd-run":
                os.kill(int(pid), signal.SIGKILL)
            else:
                process.terminate()
        process.wait(timeout=30)
    assert process.returncode != 0
    assert not root.exists()
    assert not (tmp_path / "summary.json").exists()
    status = subprocess.run(
        ["systemctl", "--user", "is-active", f"agent-lb-benchmark-{root.name}.service"],
        capture_output=True,
        text=True,
    )
    assert status.stdout.strip() == "inactive"


@pytest.mark.parametrize("alias, scenarios", [("quick", {"memory", "retries"}), ("all", None)])
def test_aliases_select_scenarios(tmp_path, alias, scenarios):
    scenarios = scenarios or {path.stem for path in (Path(__file__).parents[1] / "conf/scenario").glob("*.yaml")}
    result = invoke("-m", alias, "baseline=missing.json", f"hydra.sweep.dir={tmp_path}", check=False)
    assert set(re.findall(r"scenario=(\w+)", result.stdout)) == scenarios
    assert "Starting" not in result.stdout


def test_serial_sweep_and_baseline(tmp_path):
    result = invoke("-m", "workload.concurrency=1,2", f"hydra.sweep.dir={tmp_path}")
    assert result.stdout.index("peak worker RSS") < result.stdout.index("#1 :")
    lines = result.stdout.splitlines()
    assert all(re.match(r"\d\d:\d\d:\d\d INFO ", line) for line in lines)
    assert lines[-1].endswith(f" Open the report: {(tmp_path / 'report.html').as_uri()}")
    assert result.stdout.count("Open the report") == 1
    for job in (0, 1):
        out = tmp_path / str(job)
        summary = json.loads((out / "summary.json").read_text())
        assert summary["outcomes"]["completed"] == summary["provider"]["received"] == job + 1
        assert summary["oom_kills"] == 0
        assert summary["peak_rss_mib"] > 0
        samples = [json.loads(line) for line in (out / "measurements.jsonl").read_text().splitlines()]
        assert len(samples) == summary["samples"]
        assert max(sample["rss_mib"] for sample in samples) == summary["peak_rss_mib"]
        assert {sample["phase"] for sample in samples} == {"warmup", "burst_1", "idle_1"}
        assert (out / ".hydra/config.yaml").exists()
        assert not list(out.rglob("*.db"))
        assert not list(out.rglob("*.key"))
        assert "Sampled worker RSS" in (out / "report.html").read_text()

    combined = (tmp_path / "report.html").read_text()
    assert combined.count("<article ") == 2
    assert 'data-tab="Overview"' in combined
    assert 'data-tab="Smoke"' in combined
    regenerated = tmp_path / "regenerated.html"
    report(tmp_path, "-o", regenerated)
    assert regenerated.read_text() == combined

    baseline = tmp_path / "0/summary.json"
    mismatch = invoke(f"baseline={baseline}", f"hydra.run.dir={tmp_path}/bad", check=False)
    assert mismatch.returncode != 0 and "Baseline must have the same" in mismatch.stderr
    single = invoke("workload.concurrency=1", f"baseline={baseline}", f"hydra.run.dir={tmp_path}/good")
    assert single.stdout.splitlines()[-1].endswith((tmp_path / "good/report.html").as_uri())
    comparison = json.loads((tmp_path / "good/summary.json").read_text())["comparison"]
    assert comparison["same_runtime"] and comparison["runs"] == [1, 1]
    rows = {row["metric"]: row for row in comparison["metrics"]}
    assert rows["provider.received"]["before"] == rows["provider.received"]["after"]
    assert rows["peak_rss_mib"]["before"]["median"] == json.loads(baseline.read_text())["peak_rss_mib"]
    report(tmp_path / "good", "--baseline", baseline, "-o", regenerated)
    assert regenerated.read_text() == (tmp_path / "good/report.html").read_text()

    changed = json.loads(baseline.read_text())
    changed["outcomes"]["completed"] = 0
    changed["kernel"] = "other"
    earlier = tmp_path / "earlier"
    for repeat, received in enumerate((5, 7, 90)):
        (earlier / str(repeat)).mkdir(parents=True)
        changed["provider"]["received"] = received
        (earlier / str(repeat) / "summary.json").write_text(json.dumps(changed))
    report(tmp_path / "0", tmp_path / "good", "--baseline", earlier, "-o", regenerated)
    page = regenerated.read_text()
    assert "(3 runs)" in page and "(2 runs)" in page and "kernel" in page
    assert "<th>provider.received</th><td>7 (5 to 90)</td><td>1</td><td>-6 (-86%)</td>" in page
    assert "<th>outcomes.completed</th><td>0</td><td>1</td><td>+1</td>" in page

    other = json.loads((tmp_path / "good/summary.json").read_text())
    other["source"]["benchmark_sha256"] = "other"
    (tmp_path / "good/summary.json").write_text(json.dumps(other))
    mixed = report(tmp_path / "0", tmp_path / "good", "--baseline", earlier, "-o", regenerated, check=False)
    assert mixed.returncode != 0 and "must use the same benchmark" in mixed.stderr

    changed["source"]["revision"] = "</pre><script>throw 1</script>"
    baseline.write_text(json.dumps(changed))
    report(baseline, "-o", regenerated)
    saved_html = regenerated.read_text()
    assert "&lt;script&gt;" in saved_html and "<script>throw" not in saved_html
    assert str(tmp_path) not in saved_html
    invalid = report(tmp_path / "1", "--baseline", baseline, "-o", regenerated, check=False)
    assert invalid.returncode != 0 and "Baseline must have the same" in invalid.stderr
    assert regenerated.read_text() == saved_html
