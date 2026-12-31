"""Orchestrate the provider and clients inside the disposable user service."""

import asyncio
import json
from pathlib import Path

from tests.e2e.bridge_fixture import _bridge_server

from .metrics import Meter, counters, prepare
from .streams import Streams


async def run() -> None:
    config = json.loads(Path("job.json").read_text())
    worker = prepare(config["environment"])
    scenario, workload = config["scenario"], config["workload"]
    if scenario["name"] in {"storage", "slow_reader", "failover"}:
        from .bridge import Bridge

        experiment = Bridge(scenario, workload)
    else:
        experiment = Streams(scenario, workload)
    try:
        async with _bridge_server(Path.home(), handler=experiment.handler, worker_module="benchmark.worker") as (
            client,
            _,
            pid,
        ):
            with Meter(pid, worker) as meter:
                result = await experiment.run(client, meter)
                (await client.get("/health/ready")).raise_for_status()
            result.update(meter.report())
    finally:
        if counters(worker / "memory.events")["oom_kill"]:
            raise RuntimeError("Worker exceeded its memory budget")
    if scenario["name"] == "storage":
        from .storage import cleanup

        result.update(await cleanup(scenario["cutoff_days"]))
    (Path.home() / "result.json").write_text(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(run())
