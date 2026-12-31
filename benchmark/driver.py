"""Orchestrate the provider and clients inside the disposable user service."""

import asyncio
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tests.e2e.bridge_fixture import _bridge_server

from .metrics import Meter, counters, prepare
from .streams import Streams


@contextmanager
def _worker_oom_guard(worker: Path) -> Iterator[None]:
    try:
        yield
    finally:
        error_active = sys.exc_info()[0] is not None
        try:
            oom_kills = counters(worker / "memory.events")["oom_kill"]
        except (KeyError, OSError, ValueError):
            if not error_active:
                raise
        else:
            if oom_kills:
                raise RuntimeError("Worker exceeded its memory budget")


async def run() -> None:
    config = json.loads(Path("job.json").read_text())
    worker = prepare(config["environment"])
    scenario, workload = config["scenario"], config["workload"]
    if scenario["name"] in {"storage", "slow_reader", "failover"}:
        from .bridge import Bridge

        experiment = Bridge(scenario, workload)
    else:
        experiment = Streams(scenario, workload)
    with _worker_oom_guard(worker):
        async with _bridge_server(Path.home(), handler=experiment.handler, worker_module="benchmark.worker") as (
            client,
            _,
            pid,
        ):
            with Meter(pid, worker) as meter:
                result = await experiment.run(client, meter)
                (await client.get("/health/ready")).raise_for_status()
            result.update(meter.report())
    if scenario["name"] == "storage":
        from .storage import cleanup

        result.update(await cleanup(scenario["cutoff_days"]))
    (Path.home() / "result.json").write_text(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(run())
