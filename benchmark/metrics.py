"""Sample only the service process. Read cgroup counters separately."""

import asyncio
import json
import os
import signal
import socket
import threading
import time
from contextlib import suppress
from pathlib import Path

MIB = 1024**2


def group() -> Path:
    path = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split("0::/")[-1]
    if path.name != "driver" or not path.parent.name.startswith("agent-lb-benchmark-"):
        raise RuntimeError("Expected the delegated benchmark service")
    if [name for _, name in socket.if_nameindex()] != ["lo"]:
        raise RuntimeError("Expected a private loopback network")
    return path


def prepare(limits: dict) -> Path:
    driver = group()
    parent = driver.parent
    if int((parent / "memory.max").read_text()) != (limits["worker_mib"] + limits["driver_mib"]) * MIB:
        raise RuntimeError("Expected an enforced memory limit")
    if int((parent / "memory.swap.max").read_text()) != 0:
        raise RuntimeError("Expected swap disabled")
    (parent / "cgroup.subtree_control").write_text("+cpu +memory +pids")
    (driver / "memory.max").write_text(str(limits["driver_mib"] * MIB))
    worker = parent / "worker"
    worker.mkdir()
    (worker / "memory.max").write_text(str(limits["worker_mib"] * MIB))
    (worker / "cpu.max").write_text(f"{limits['worker_cpu_percent'] * 1000} 100000")
    return worker


def counters(path: Path) -> dict:
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


class Meter:
    def __init__(self, pid: int, worker: Path):
        self.pid = pid
        self.worker = worker
        self.process = Path("/proc") / str(pid)
        if str(pid) not in (worker / "cgroup.procs").read_text().split():
            raise RuntimeError("Agent LB is outside its assigned cgroup")
        self.start = time.monotonic()
        self.phase = "warmup"
        self.records: list[dict] = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._monitor, daemon=True)
        self.error = None

    def elapsed(self) -> float:
        return round(time.monotonic() - self.start, 4)

    def _sample(self) -> dict:
        status = {}
        for line in (self.process / "status").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in {"VmRSS", "RssAnon", "Threads"}:
                status[key] = int(value.split()[0])
        fds = list((self.process / "fd").iterdir())
        sockets = 0
        for fd in fds:
            with suppress(FileNotFoundError):
                sockets += os.readlink(fd).startswith("socket:")
        return {
            "elapsed_s": self.elapsed(),
            "phase": self.phase,
            "rss_mib": round(status["VmRSS"] / 1024, 2),
            "anon_mib": round(status["RssAnon"] / 1024, 2),
            "threads": status["Threads"],
            "fds": len(fds),
            "sockets": sockets,
            "cgroup_mib": round(int((self.worker / "memory.current").read_text()) / MIB, 2),
        }

    def _monitor(self) -> None:
        try:
            while not self.stop.wait(0.075):
                self.records.append(self._sample())
        except Exception as exc:
            self.error = exc

    def __enter__(self):
        self.records.append(self._sample())
        self.thread.start()
        return self

    def __exit__(self, kind, value, traceback):
        self.stop.set()
        self.thread.join()
        if kind is None:
            if self.error is not None:
                raise self.error
            self.records.append(self._sample())

    async def snapshot(self) -> dict:
        path = Path.home() / "snapshot.json"
        os.kill(self.pid, signal.SIGUSR1)
        async with asyncio.timeout(5):
            while not path.exists():
                await asyncio.sleep(0.02)
        result = json.loads(path.read_text())
        path.unlink()
        return result

    def report(self) -> dict:
        with (Path.home() / "measurements.jsonl").open("w") as handle:
            for record in self.records:
                handle.write(json.dumps(record) + "\n")
        peaks = {
            f"peak_{key}": max(row[key] for row in self.records) for key in ("rss_mib", "anon_mib", "fds", "sockets")
        }
        phases = {}
        for row in self.records:
            phase = phases.setdefault(row["phase"], {"peak_rss_mib": 0})
            phase["peak_rss_mib"] = max(row["rss_mib"], phase["peak_rss_mib"])
            phase["end_rss_mib"] = row["rss_mib"]
        return {
            **peaks,
            "phases": phases,
            "duration_s": self.records[-1]["elapsed_s"],
            "samples": len(self.records),
            "cgroup_peak_mib": round(int((self.worker / "memory.peak").read_text()) / MIB, 2),
            "cpu_s": counters(self.worker / "cpu.stat")["usage_usec"] / 1_000_000,
            "oom_kills": counters(self.worker / "memory.events")["oom_kill"],
        }
