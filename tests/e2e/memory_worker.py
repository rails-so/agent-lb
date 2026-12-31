"""Run Agent LB. The first SIGUSR1 starts tracing; each one lists the large live allocations made since then."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import signal
import tracemalloc
from pathlib import Path

LARGE = 512 * 1024


def _write() -> None:
    if not tracemalloc.is_tracing():
        tracemalloc.start(6)
    gc.collect()
    traces = [trace for trace in tracemalloc.take_snapshot().traces if trace.size >= LARGE]
    path = Path(os.environ["AGENT_LB_DATA_DIR"]) / "large.tmp"
    path.write_text(json.dumps([[trace.size, trace.traceback.format()] for trace in traces]))
    path.replace(path.with_suffix(".json"))


def main() -> None:
    signal.signal(signal.SIGUSR1, lambda *_: asyncio.get_running_loop().call_soon_threadsafe(_write))
    from app.cli import main as serve

    serve()


if __name__ == "__main__":
    main()
