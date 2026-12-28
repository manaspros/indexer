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
