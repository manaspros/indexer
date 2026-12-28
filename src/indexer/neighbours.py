"""Words that stand side by side in a query, and how many of them a text keeps together.

Used on results that keyword search already returned. It stores nothing and knows no statistics, so a score
depends only on the query and the text at hand.
"""
from __future__ import annotations

from functools import lru_cache
from itertools import pairwise

from .lexical import _TOKEN, STOPWORDS, _analyse, _normalise


def _split(text: str) -> tuple[str, ...]:
    """Each word as one index term, in reading order, without those that searches skip."""
    terms = (_analyse(token)[:1] for token in _TOKEN.findall(_normalise(text)))
    return tuple(term for first in terms for term in first if term not in STOPWORDS)


_cached = lru_cache(maxsize=1 << 17)(_split)


def _words(text: str) -> list[str]:
    """Like _split, but several times faster on prose. No word reaches across a space, and most stretches
    between spaces repeat. Long ones are mostly unique, so caching them would only cost memory."""
    return [word for part in text.split() for word in (_cached(part) if len(part) <= 40 else _split(part))]


class Neighbours:
    """The pairs of words side by side in a query. Words that searches skip do not separate."""

    def __init__(self, query: str) -> None:
        self.pairs = frozenset(pairwise(_words(query)))

    def share(self, text: str) -> float:
        """The share of the query's pairs that the text holds, in the same order."""
        return len(self.pairs.intersection(pairwise(_words(text)))) / max(1, len(self.pairs))
