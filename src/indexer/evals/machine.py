"""How busy the machine was. A latency measured on a busy laptop means little without it."""

from __future__ import annotations

import ctypes
import os
import sys


def _ticks() -> tuple[int, int] | None:
    """Idle and total processor time since start-up."""
    if sys.platform == "win32":
        idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
        if not ctypes.windll.kernel32.GetSystemTimes(*map(ctypes.byref, (idle, kernel, user))):
            return None
        return idle.value, kernel.value + user.value  # kernel time includes idle time
    try:
        with open("/proc/stat", encoding="ascii") as f:
            values = [int(v) for v in f.readline().split()[1:9]]
    except (OSError, ValueError):
        return None
    return values[3] + values[4], sum(values)


class Load:
    """Mean processor use, 0 to 1, between creation and `read`. None where it cannot be measured."""

    def __init__(self) -> None:
        self._start = _ticks()

    def read(self) -> float | None:
        end = _ticks()
        if self._start is None or end is None or end[1] <= self._start[1]:
            return None
        return round(1 - (end[0] - self._start[0]) / (end[1] - self._start[1]), 3)


def describe() -> dict[str, object]:
    return {"platform": sys.platform, "processors": os.cpu_count()}
