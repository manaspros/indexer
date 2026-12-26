"""Cut an item into searchable pieces that point back into its body."""

from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import pairwise
from typing import NamedTuple

from .models import Item

MAX_CHARS = 1500
MIN_SECTION_CHARS = 100  # a shorter section, such as a lone heading, joins the next one
CONVERSATION_KINDS = frozenset({"message", "comment"})

_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(\S.*)")
_FENCE = re.compile(r" {0,3}(```|~~~)")
# Strongest boundary first: paragraph, sentence or line, word.
_BOUNDARIES = (
    re.compile(r"\n[ \t\r]*\n\s*"),
    re.compile(r"[.!?][\"')\]]*\s+|[。！？]|\n"),
    re.compile(r"\s+"),
)


class Piece(NamedTuple):
    start: int
    prefix: str
    text: str


def chunk_item(item: Item, container_name: str, thread_root: Item | None = None) -> list[Piece]:
    """`thread_root` is ignored unless it is in the item's own container: its readers may differ."""
    body = item.body
    conversation = item.kind in CONVERSATION_KINDS
    if conversation:
        location = _conversation_location(item, container_name, thread_root)
    else:
        location = [_shorten(item.title, 200)]

    whole = _trim(body, 0, len(body))
    if whole is None:
        return [Piece(0, _join(location), "")] if item.title.strip() else []
    if whole[1] - whole[0] <= MAX_CHARS or conversation:
        sections = [(0, len(body), [])]
    else:
        sections = list(_sections(body))
    return [
        Piece(start, _join(location + path), body[start:end])
        for section_start, section_end, path in sections
        for start, end in _split(body, section_start, section_end)
    ]


def _conversation_location(item: Item, container_name: str, root: Item | None) -> list[str]:
    parts = [_shorten(container_name, 80)]
    if root is not None and root.id != item.id and root.container_id == item.container_id:
        parts.append(_shorten(root.title or root.body, 180))
    title = _shorten(item.title, 180)
    if title not in parts:
        parts.append(title)
    return parts


def _sections(body: str) -> Iterator[tuple[int, int, list[str]]]:
    path: list[tuple[int, str]] = []
    start = position = 0
    fence: str | None = None
    for line in body.splitlines(keepends=True):
        if marker := _FENCE.match(line):
            if fence is None:
                fence = marker[1]
            elif fence == marker[1]:
                fence = None
        elif fence is None and (heading := _HEADING.match(line)):
            if position - start >= MIN_SECTION_CHARS:
                yield start, position, [name for _, name in path]
                start = position
            level = len(heading[1])
            name = _shorten(heading[2].rstrip().rstrip("#"), 100)
            path = [(depth, text) for depth, text in path if depth < level] + [(level, name)]
        position += len(line)
    yield start, len(body), [name for _, name in path]


def _split(body: str, start: int, end: int, strength: int = 0) -> Iterator[tuple[int, int]]:
    """Pack as many neighbouring parts as fit; cut a part that does not fit at a weaker boundary."""
    span = _trim(body, start, end)
    if span is None:
        return
    start, end = span
    if end - start <= MAX_CHARS:
        yield span
        return
    if strength == len(_BOUNDARIES):
        for cut in range(start, end, MAX_CHARS):
            yield cut, min(cut + MAX_CHARS, end)
        return
    cuts = [start, *(match.end() for match in _BOUNDARIES[strength].finditer(body, start, end)), end]
    parts = [part for left, right in pairwise(cuts) if (part := _trim(body, left, right))]
    packed_start, packed_end = parts[0]
    for part_start, part_end in parts[1:]:
        if part_end - packed_start > MAX_CHARS:
            yield from _split(body, packed_start, packed_end, strength + 1)
            packed_start = part_start
        packed_end = part_end
    yield from _split(body, packed_start, packed_end, strength + 1)


def _trim(body: str, start: int, end: int) -> tuple[int, int] | None:
    while start < end and body[start].isspace():
        start += 1
    while end > start and body[end - 1].isspace():
        end -= 1
    return (start, end) if start < end else None


def _shorten(text: str, limit: int) -> str:
    return " ".join(text[: limit * 4].split())[:limit].rstrip()


def _join(parts: list[str]) -> str:
    return " > ".join(part for part in parts if part)
