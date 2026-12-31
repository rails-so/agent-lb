"""Run one isolated Agent LB worker per Hydra job."""

import fcntl
import hashlib
import json
import logging
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import hydra
from hydra.core.hydra_config import HydraConfig
from hydra.types import RunMode
from hydra.utils import to_absolute_path
from omegaconf import OmegaConf

from .report import announce_report, outcome, write_report
from .results import compare, matching, read_baseline
from .settings import BenchmarkConfig, Environment, check_ranges, register_schemas

ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("benchmark")
SWEEPS: dict[tuple[Path, Path | None], list[Path]] = {}


def _acquire_checkout_lock(handle, lock: Path) -> None:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise RuntimeError(f"Another benchmark is already running in this checkout (lock: {lock})") from exc


def revision() -> str:
    for command in (["sl", "log", "-r", ".", "-T", "{node}"], ["git", "rev-parse", "HEAD"]):
        if shutil.which(command[0]):
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                return result.stdout.strip()
    return "unknown"


def stage(root: Path) -> dict:
    digest = hashlib.sha256()
    benchmark = hashlib.sha256()
    for folder in ("app", "config", "benchmark"):
        for source in sorted((ROOT / folder).rglob("*")):
            relative = source.relative_to(ROOT)
            if "static" in relative.parts or "__pycache__" in relative.parts:
                continue
            if folder == "benchmark" and (relative.parts[1] == "tests" or source.name == "report.py"):
                continue
            if source.suffix not in {".py", ".ini", ".mako", ".json", ".yaml", ".sql", ".toml"}:
                continue
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            active = benchmark if folder == "benchmark" else digest
            active.update(str(relative).encode())
            active.update(target.read_bytes())
    (root / "tests/e2e").mkdir(parents=True)
    for path in ("tests/__init__.py", "tests/e2e/bridge_fixture.py"):
        shutil.copyfile(ROOT / path, root / path)
        benchmark.update(path.encode())
        benchmark.update((root / path).read_bytes())
    return {
        "revision": revision(),
        "app_config_sha256": digest.hexdigest(),
        "benchmark_sha256": benchmark.hexdigest(),
        "lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
    }


def launch(root: Path, state: Path, environment: Environment) -> None:
    unit = f"agent-lb-benchmark-{root.name}.service"
    properties = [
        *(f"{name}={value}" for name, value in environment.service.items()),
        f"MemoryMax={environment.worker_mib + environment.driver_mib}M",
        f"ReadWritePaths={state}",
    ]
    for path in {sys.prefix, sys.base_prefix}:
        if not Path(path).is_relative_to("/usr"):
            properties.append(f'BindReadOnlyPaths="{path}"')
    alias = Path(sys._base_executable).parents[1]
    if alias.is_symlink():
        properties.append(f'BindReadOnlyPaths="{sys.base_prefix}":"{alias}"')
    cmd = [
        "systemd-run",
        "--user",
        "--wait",
        "--collect",
        "--quiet",
        "--pipe",
        "--service-type=exec",
        "--expand-environment=no",
        f"--unit={unit}",
        f"--working-directory={root}",
        *(f"--property={item}" for item in properties),
        "/usr/bin/env",
        "-i",
        f"HOME={state}",
        f"TMPDIR={state}",
        "PATH=/usr/bin:/bin",
        "LC_ALL=C.UTF-8",
        sys.executable,
        "-B",
        "-m",
        "benchmark.driver",
    ]
    try:
        subprocess.run(cmd, check=True, timeout=environment.timeout_s + 35)
    except (KeyboardInterrupt, subprocess.SubprocessError):
        subprocess.run(["systemctl", "--user", "stop", unit], timeout=20, stderr=subprocess.DEVNULL)
        raise


register_schemas()


@hydra.main(config_path="conf", config_name="config")
def main(cfg: BenchmarkConfig) -> None:
    """Run one benchmark job.

    At runtime, cfg is an OmegaConf DictConfig and not a BenchmarkConfig. This is expected in Hydra.
    The annotation helps editors and type checkers. The DictConfig checks types at runtime, including on assignment.
    To get a real BenchmarkConfig, call OmegaConf.to_object(cfg). That object no longer checks types at runtime.
    """
    job = HydraConfig.get()
    runtime = job.runtime
    check_ranges(cfg)
    config = OmegaConf.to_container(cfg, resolve=True, throw_on_missing=True, enum_to_str=True)
    baseline = config.pop("baseline")
    config.pop("repeat")
    output = Path(runtime.output_dir)
    earlier = Path(to_absolute_path(baseline)) if baseline is not None else None
    previous = read_baseline(earlier) if earlier else None
    lock = ROOT / ".local/benchmarks/.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle, tempfile.TemporaryDirectory(prefix="albbench-", dir="/tmp") as temp:
        _acquire_checkout_lock(handle, lock)
        root = Path(temp)
        state = root / "state"
        state.mkdir()
        (root / "job.json").write_text(json.dumps(config))
        source = stage(root)
        if previous:
            previous = matching(previous, config, [source])
        LOG.info("Starting %s in %s", cfg.scenario.name, os.path.relpath(output))
        launch(root, state, cfg.environment)
        result = json.loads((state / "result.json").read_text())
        result.update(
            schema=1, config=config, source=source, python=platform.python_version(), kernel=platform.release()
        )
        if previous:
            result["comparison"] = compare([result], previous)
        shutil.copyfile(state / "measurements.jsonl", output / "measurements.jsonl")
        (output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
        LOG.info("Finished. Completed %s, peak worker RSS %.1f MiB", outcome(result), result["peak_rss_mib"])
    write_report([output], output / "report.html", earlier)
    if job.mode == RunMode.MULTIRUN:
        SWEEPS.setdefault((Path(to_absolute_path(job.sweep.dir)), earlier), []).append(output)
    else:
        announce_report(output / "report.html")


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, signal.default_int_handler)
    main()
    for (directory, earlier), runs in SWEEPS.items():
        write_report(runs, directory / "report.html", earlier)
        announce_report(directory / "report.html")
