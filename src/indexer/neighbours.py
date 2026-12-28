"""Words that stand side by side in a query, and how many of them a text keeps together.

Used on results that keyword search already returned. It stores nothing and knows no statistics, so a score
depends only on the query and the texts that this search may show.
"""
from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from itertools import pairwise

from .lexical import _ALL_SEPARATORS, _IS_UNSPACED, _TOKEN, STOPWORDS, _normalise, _stemmed

MAX_WORK = 50_000       # per search; one unit is about a microsecond, and prose needed at most 30,000
MAX_TEXT = 4_000        # characters read of one text; a passage with its title is shorter
_CACHED_LENGTH = 24     # most stretches between spaces in prose are shorter, and they repeat


def _word(token: str) -> str:
    """The token as one word, or "" if searches skip it. Identifiers and paths stay whole.

    So do stretches of scripts written without spaces: only the same stretch is the same word."""
    parts = [] if token[-1] in "+#" else [part for part in _ALL_SEPARATORS.split(token) if part]
    if token[-1] not in "+#" and not parts:
        return ""
    word = token if len(parts) != 1 else parts[0]
    word = word.casefold() if len(parts) != 1 or _IS_UNSPACED.search(word) else _stemmed(word)
    return "" if word in STOPWORDS else word


def _split(stretch: str) -> tuple[str, ...]:
    return tuple(filter(None, map(_word, _TOKEN.findall(_normalise(stretch)))))


# Plain short stretches only, so that the cache stays below about 50 MB whatever the texts hold.
_cached_split = lru_cache(maxsize=1 << 16)(_split)


class Splitter:
    """Splits the texts of one search into words, and stops at a fixed amount of work.

    Only stretches that are new in this search count, whether or not they are cached from an earlier one.
    So the same texts in the same order always give the same words."""

    def __init__(self, work: int | None = None) -> None:
        self.left = MAX_WORK if work is None else work
        self._known: dict[str, tuple[str, ...]] = {}

    def words(self, text: str) -> list[str]:
        """The words in reading order, or none once the work is used up."""
        text = text[:MAX_TEXT]
        if not text.isascii():
            text = text.replace("\ufdfa", " ").replace("\ufdfb", " ")     # one character, up to 18 letters
        words: list[str] = []
        for stretch in text.split():        # no word reaches across a space
            found = self._known.get(stretch)
            if found is None:
                if self.left <= 0:
                    return []
                plain = stretch.isascii()
                found = (_cached_split if plain and len(stretch) <= _CACHED_LENGTH else _split)(stretch)
                self._known[stretch] = found
                self.left -= 1 + len(found) + len(stretch) // (24 if plain else 3)
            words += found
        return words


def pairs(words: Sequence[str]) -> frozenset[tuple[str, str]]:
    """Words side by side. Those that searches skip are not in `words`, so they do not separate."""
    return frozenset(pairwise(words))


def share(wanted: frozenset[tuple[str, str]], words: Sequence[str]) -> float:
    """The share of the wanted pairs that the words hold, in the same order."""
    return len(wanted.intersection(pairwise(words))) / max(1, len(wanted))
