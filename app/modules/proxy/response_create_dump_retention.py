from __future__ import annotations

import logging
import time
from collections import defaultdict
from pathlib import Path

logger = logging.getLogger("app.modules.proxy.service")

PAYLOAD_SUFFIX = ".response-create.json.gz"
META_SUFFIX = ".meta.json"
MAX_AGE_SECONDS = 7 * 86400
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_DUMPS = 500
_WRITE_SECONDS = 3600


def prune_response_create_dumps(dump_dir: Path) -> int:
    """Remove old dumps, and the oldest ones above the size or count limit. A dump and its metadata go together."""
    dumps: dict[str, list[tuple[Path, float, int]]] = defaultdict(list)
    for suffix in (PAYLOAD_SUFFIX, META_SUFFIX):
        for path in dump_dir.glob(f"*{suffix}"):
            try:
                stat = path.stat()
            except OSError:
                continue
            dumps[path.name.removesuffix(suffix)].append((path, stat.st_mtime, stat.st_size))
    now = time.time()
    total = removed = 0
    newest_first = sorted(dumps.values(), key=lambda files: max(modified for _, modified, _ in files), reverse=True)
    for number, files in enumerate(newest_first, 1):
        age = now - max(modified for _, modified, _ in files)
        total += sum(size for _, _, size in files)
        being_written = len(files) == 1 and age < _WRITE_SECONDS
        within_limits = age <= MAX_AGE_SECONDS and total <= MAX_TOTAL_BYTES and number <= MAX_DUMPS
        if being_written or within_limits:
            continue
        try:
            for path, _, _ in files:
                path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to remove a response.create dump", exc_info=True)
            continue
        removed += 1
    if removed:
        logger.info("Removed response.create dumps count=%s", removed)
    return removed
