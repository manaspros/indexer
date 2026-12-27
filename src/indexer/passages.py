"""Choose which part of a search hit to show when there is no room for all of it."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence

from .lexical import tokenize

LONG_PASSAGES = 5
SHORT_PASSAGE_CHARS = 600
SLACK = 1.25        # a text this much too long is shown whole: cutting it would save little
_SENTENCE = re.compile(r"[^\n.!?。！？]*(?:[.!?。！？]+(?=\s|$)|[。！？]|\n|$|[.!?])\s*")


def word_weights(queries: Iterable[str], texts: Sequence[str]) -> dict[str, float]:
    """What each query word is worth: less if many of the texts have it, as "the" does."""
    seen = Counter(word for text in texts for word in set(tokenize(text)))
    return {word: math.log(1 + len(texts) / seen[word])
            for query in queries for word in tokenize(query) if seen[word]}


def best_window(text: str, weights: Mapping[str, float], size: int) -> tuple[int, int]:
    """Start and length of whole sentences, up to `size` characters, that hold the most query words.

    The start of the text if none does."""
    if len(text) <= size * SLACK:
        return 0, len(text)
    pieces = _pieces(text, size)
    words = [weights.keys() & set(tokenize(text[start:end])) for start, end in pieces]
    best, found = 0.0, [(pieces[0][0], pieces[0][1])]
    for first, (start, _) in enumerate(pieces):
        last = first
        while last + 1 < len(pieces) and pieces[last + 1][1] - start <= size:
            last += 1
        held = set().union(*words[first:last + 1])
        score = sum(weights[word] for word in sorted(held))
        if first == 0 or score > best:
            best, found = score, []
        if score == best:
            found.append((start, pieces[last][1]))
        if last + 1 == len(pieces):     # later windows only hold less
            break
    # Of equally good windows the middle one has text on both sides of the match.
    start, end = found[len(found) // 2] if best else found[0]
    return start, end - start


def _pieces(text: str, size: int) -> list[tuple[int, int]]:
    """Sentences and lines, with long ones cut at a space."""
    out: list[tuple[int, int]] = []
    for sentence in _SENTENCE.finditer(text):
        start, end = sentence.span()
        while end - start > size:
            space = text.rfind(" ", start + size // 2, start + size)
            cut = space + 1 if space > 0 else start + size
            out.append((start, cut))
            start = cut
        if end > start:
            out.append((start, end))
    return out
