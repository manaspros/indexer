"""Which processor cores a run measures on: the fastest ones, the same for every design.

A laptop mixes fast and slow cores, and a measurement on the slow ones is not comparable. A short probe times
one fixed loop on each logical processor. The choice is kept in the cache folder, so that a resumed run uses
the same cores.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import psutil


def fastest(speeds: dict[int, float], n: int) -> list[int]:
    """The n fastest, passing over a neighbour of one already taken: often two threads of one core."""
    ranked = sorted(speeds, key=lambda c: (-speeds[c], c))
    picked: list[int] = []
    for cpu in ranked:
        if len(picked) < n and all(abs(cpu - other) > 1 for other in picked):
            picked.append(cpu)
    picked += [c for c in ranked if c not in picked][:n - len(picked)]      # too few apart
    return sorted(picked)


def probe(seconds: float = 0.03, rounds: int = 3) -> dict[int, float]:
    """Loops a second on each logical processor, the best of a few turns."""
    process = psutil.Process()
    before = process.cpu_affinity()
    speeds = dict.fromkeys(before, 0.0)
    try:
        for _ in range(rounds):
            for cpu in before:
                process.cpu_affinity([cpu])
                done, start = 0, time.perf_counter()
                while time.perf_counter() - start < seconds:
                    sum(range(1000))
                    done += 1
                speeds[cpu] = max(speeds[cpu], done / (time.perf_counter() - start))
    finally:
        process.cpu_affinity(before)
    return speeds


def choose(cache: Path, n: int) -> list[int]:
    kept = cache / "cores.json"
    known = json.loads(kept.read_text("utf-8")) if kept.exists() else {}
    if str(n) not in known:
        known[str(n)] = fastest(probe(), n)
        kept.write_text(json.dumps(known), "utf-8")
    return known[str(n)]
