"""Enter the worker cgroup before importing the Agent LB CLI."""

import asyncio
import gc
import json
import os
import signal
from pathlib import Path

from .metrics import group


def snapshot() -> None:
    from app.modules.proxy.runtime_state import RuntimeState

    streams = leases = queued = 0
    for obj in gc.get_objects():
        if type(obj) is RuntimeState:
            streams += obj.inflight_streams
            leases += len(obj.leases or {})
        if type(obj) is asyncio.Queue:
            for entry in obj._queue:
                if isinstance(entry, str) and "response.output_text.delta" in entry:
                    queued += len(entry)
    path = Path.home() / "snapshot.tmp"
    path.write_text(json.dumps({"inflight_streams": streams, "leases": leases, "queued_sse_bytes": queued}))
    path.replace(path.with_suffix(".json"))


def on_signal(signum, frame) -> None:
    asyncio.get_running_loop().call_soon(snapshot)


def run() -> None:
    (group().parent / "worker/cgroup.procs").write_text("0")
    scenario = json.loads(Path("job.json").read_text())["scenario"]["name"]
    if scenario in {"failover", "idle"}:
        os.environ["AGENT_LB_HTTP_RESPONSES_SESSION_BRIDGE_IDLE_TTL_SECONDS"] = "2"
        os.environ["AGENT_LB_HTTP_RESPONSES_SESSION_BRIDGE_CODEX_IDLE_TTL_SECONDS"] = "2"
    if scenario in {"failover", "slow_reader", "cancel", "idle"}:
        signal.signal(signal.SIGUSR1, on_signal)
    from app.cli import main

    main()


if __name__ == "__main__":
    run()
