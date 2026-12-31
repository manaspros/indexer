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

# A Slack channel mention, also when it was cut short. Hidden and made-up channels must be equally
# impossible to find, so nothing searchable may contain an id.
_CHANNEL_REF = re.compile(r"<#[A-Z0-9]*(?:\|[^>\n]*)?>?")
# Used only while splitting: the first character of a mention, and the rest of it.
_REF_START, _REF_REST = "\ue001", "\ue000"
_OWN_MARKS = str.maketrans(_REF_START + _REF_REST, "\ufffd\ufffd")


class Piece(NamedTuple):
    start: int
    prefix: str
    text: str


def chunk_item(item: Item, container_name: str, thread_root: Item | None = None) -> list[Piece]:
    """`thread_root` is ignored unless it is in the item's own container: its readers may differ."""
    # translate() looks up every character, so only a body that holds a mark pays for it.
    marked = _REF_START in item.body or _REF_REST in item.body
    body = item.body.translate(_OWN_MARKS) if marked else item.body
    text = item.body
    if item.source == "slack":
        body = _CHANNEL_REF.sub(lambda m: _REF_START + _REF_REST * (len(m[0]) - 1), body)
        text = _CHANNEL_REF.sub(_blank, text)
    conversation = item.kind in CONVERSATION_KINDS
    if conversation:
        location = _conversation_location(item, container_name, thread_root)
    else:
        location = [_shorten(_title(item), 200)]

    whole = _trim(body, 0, len(body))
    if whole is None:
        return [Piece(0, _join(location), "")] if _title(item).strip() else []
    if whole[1] - whole[0] <= MAX_CHARS or conversation:
        sections = [(0, len(body), [])]
    else:
        sections = list(_sections(body))
    return [
        Piece(start, _join(location + path), text[start:end])
        for section_start, section_end, path in sections
        for start, end in _split(body, section_start, section_end)
    ]


def _conversation_location(item: Item, container_name: str, root: Item | None) -> list[str]:
    parts = [_shorten(container_name, 80)]
    if root is not None and root.id != item.id and root.container_id == item.container_id:
        parts.append(_shorten(_title(root) or _without_refs(root, root.body), 180))
    title = _shorten(_title(item), 180)
    if title not in parts:
        parts.append(title)
    return parts


def _title(item: Item) -> str:
    return _without_refs(item, item.title)


def _without_refs(item: Item, text: str) -> str:
    return _CHANNEL_REF.sub(" ", text) if item.source == "slack" else text


def _blank(ref: re.Match[str]) -> str:
    """As long as the mention, with no searchable word. Spaces in the middle, because phrase search
    collapses them: the length of an id cannot be told either."""
    return "\u25a1" + " " * (len(ref[0]) - 2) + "\u25a1"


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
            name = heading[2].rstrip().rstrip("#").replace(_REF_START, " ").replace(_REF_REST, "")
            name = _shorten(name, 100)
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
        while start < end:
            cut = _outside_ref(body, start, min(start + MAX_CHARS, end))
            yield start, cut
            start = cut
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


def _outside_ref(body: str, start: int, cut: int) -> int:
    """Move a cut inside a mention to its start, or to its end if the mention starts the chunk."""
    before = cut
    while before < len(body) and body[before] == _REF_REST:
        before -= 1
    if before > start:
        return before
    while cut < len(body) and body[cut] == _REF_REST:
        cut += 1
    return cut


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
