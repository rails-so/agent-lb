"""Orchestrate the provider and clients inside the disposable user service."""

import asyncio
import json
from pathlib import Path

from tests.e2e.bridge_fixture import _bridge_server

from .bridge import Bridge
from .http import Bodies, Cancel, Idle
from .metrics import Meter, counters, prepare
from .storage import Storage
from .streams import Streams

SCENARIOS = {
    "smoke": Streams,
    "memory": Streams,
    "retries": Streams,
    "failover": Bridge,
    "slow_reader": Bridge,
    "bodies": Bodies,
    "cancel": Cancel,
    "idle": Idle,
    "storage": Storage,
}


async def run() -> None:
    config = json.loads(Path("job.json").read_text())
    worker = prepare(config["environment"])
    scenario = config["scenario"]
    experiment = SCENARIOS[scenario["name"]](scenario, config["workload"])
    meter = Meter(worker)
    try:
        if isinstance(experiment, (Bodies, Storage)):
            result = await experiment.measure(meter)
        else:
            async with _bridge_server(Path.home(), handler=experiment.handler, worker_module="benchmark.worker") as (
                client,
                _,
                pid,
            ):
                with meter.follow(pid):
                    result = await experiment.run(client, meter)
                    (await client.get("/health/ready")).raise_for_status()
        result.update(meter.report())
    finally:
        if counters(worker / "memory.events")["oom_kill"]:
            raise RuntimeError("Worker exceeded its memory budget")
    (Path.home() / "result.json").write_text(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(run())
