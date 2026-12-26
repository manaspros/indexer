"""Bootstrap intervals over questions. The seed is fixed, so a report can be reproduced from its run."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

DRAWS = 10_000


@dataclass(frozen=True)
class Paired:
    n: int
    diff: float
    low: float
    high: float
    # True difference found 80% of the time at 95% confidence. None if no question's scores differ.
    detectable: float | None


def _bounds(values: np.ndarray) -> tuple[float, float]:
    if (values == values[0]).all():
        return float(values[0]), float(values[0])
    rng = np.random.default_rng(1)
    means = np.concatenate(
        [values[rng.integers(0, len(values), (1000, len(values)))].mean(axis=1) for _ in range(DRAWS // 1000)]
    )
    low, high = np.percentile(means, [2.5, 97.5])
    return float(low), float(high)


def interval(values: Sequence[float]) -> tuple[float, float, float] | None:
    """Mean and its 95% interval. Pass one value per question."""
    if not values:
        return None
    array = np.asarray(values, float)
    return (float(array.mean()), *_bounds(array))


def paired(a: Mapping[str, float], b: Mapping[str, float]) -> Paired | None:
    """a minus b over the questions both have."""
    shared = sorted(a.keys() & b.keys())
    if not shared:
        return None
    gaps = np.array([a[q] - b[q] for q in shared], float)
    sd = float(gaps.std(ddof=1)) if len(gaps) > 1 else 0.0
    return Paired(
        len(gaps), float(gaps.mean()), *_bounds(gaps), 2.8 * sd / math.sqrt(len(gaps)) if sd else None
    )


def percentile(values: Sequence[float], q: float) -> float | None:
    return float(np.percentile(values, q * 100)) if values else None
