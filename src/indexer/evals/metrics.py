"""Retrieval metrics. `gold` holds the sets of documents that are each enough to answer the question."""

from __future__ import annotations

import math
from collections.abc import Sequence

Gold = Sequence[frozenset[str]]


def _top(ranked: Sequence[str], k: int) -> list[str]:
    return list(dict.fromkeys(ranked))[:k]


def recall(ranked: Sequence[str], gold: Gold, k: int = 10**9) -> float | None:
    """Best match to any one sufficient set. None when the question has no gold documents."""
    if not gold:
        return None
    top = set(_top(ranked, k))
    return max(len(top & needed) / len(needed) for needed in gold)


def all_evidence(ranked: Sequence[str], gold: Gold, k: int) -> float | None:
    best = recall(ranked, gold, k)
    return None if best is None else float(best == 1)


def ndcg(ranked: Sequence[str], gold: Gold, k: int) -> float | None:
    """Any document of any set is relevant. The ideal is the smallest set, so the value is capped at 1."""
    if not gold:
        return None
    relevant = frozenset().union(*gold)
    found = sum(1 / math.log2(i + 2) for i, doc in enumerate(_top(ranked, k)) if doc in relevant)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(k, min(map(len, gold)))))
    return min(1.0, found / ideal)
