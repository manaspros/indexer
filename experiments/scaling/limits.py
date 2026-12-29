"""What a run must never cross: 25 GB in the cache folder, 30 GB free on its disk, 4 GB of memory free."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import psutil

CACHE = Path.home() / ".cache/indexer-bench/scaling"
MOST_CACHE = 25e9
LEAST_DISK = 30 * 2**30
LEAST_MEMORY = 4 * 2**30


def folder_bytes(folder: Path) -> int:
    total = 0
    for root, _, files in os.walk(folder):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass        # deleted while we walked
    return total


def crossed(cache: int, disk_free: int, memory_free: int) -> str | None:
    if cache > MOST_CACHE:
        return f"the cache folder holds {cache / 1e9:.1f} GB, over {MOST_CACHE / 1e9:.0f} GB"
    if disk_free < LEAST_DISK:
        return f"only {disk_free / 2**30:.1f} GB free on the disk, under 30 GB"
    if memory_free < LEAST_MEMORY:
        return f"only {memory_free / 2**30:.1f} GB of memory free, under 4 GB"
    return None


def check(cache: Path = CACHE, walk: bool = True) -> str | None:
    cache.mkdir(parents=True, exist_ok=True)
    return crossed(folder_bytes(cache) if walk else 0, shutil.disk_usage(cache).free,
                   psutil.virtual_memory().available)


def does_not_fit(need_disk: int, need_memory: int, cache: int, disk_free: int,
                 memory_free: int) -> str | None:
    """Why a step expected to take this much more would cross a limit, or None."""
    after = crossed(cache + need_disk, disk_free - need_disk, memory_free - need_memory)
    if after is None:
        return None
    return (f"expected to need {need_disk / 1e9:.1f} GB of disk and {need_memory / 2**30:.1f} GB of memory "
            f"more, after which {after}")


def expected(size: int, disk_per_doc: float, memory_cap: float) -> tuple[int, int]:
    """(disk, memory) a step on this many documents may take, on the generous side.

    disk_per_doc is what a built design took per document at the largest size measured. A step needs it
    once for itself and half again for temporary files, upkeep and writes. Memory grows with size until
    the design's configured limit, with half a gigabyte for the process around it.
    """
    disk = int(1.5 * disk_per_doc * size)
    return disk, int(min(memory_cap, 100e3 * size) + 0.5e9)
