"""Removes HTML comments from markdown. The source does not show them, so nobody who opened the page saw them,
and they would be a place to hide text that steers ranking or gives orders to an agent.

A comment inside a code block or code span is visible and stays. Deciding what is code takes a real parser: a
fence inside an HTML block, or in a quote that ends early, is not one. So a "<!--" stays only where the parser
places it in code or in plain text. Anything it did not account for goes, which can take visible text along,
so the caller is told.
"""
from __future__ import annotations

import logging
import re
from bisect import bisect_right
from collections.abc import Callable, Iterator
from itertools import accumulate

from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

log = logging.getLogger(__name__)

OPEN, CLOSE = "<!--", "-->"
_OPENS = re.compile(OPEN)
# Beyond these the parser gets slow, so every comment goes, even in code.
MAX_LINES = 20_000
MAX_INLINE = 20_000     # characters of one paragraph


class _Unsure(Exception):
    """The parser and this module do not agree on where something is."""


def visible_markdown(text: str) -> tuple[str, bool]:
    """The text without its comments, and whether more than a certain comment was cut."""
    return _without(text, _document) if OPEN in text else (text, False)


def visible_title(text: str) -> tuple[str, bool]:
    """The same for a title. It is one line: it has code spans, but no blocks."""
    if OPEN not in text:
        return text, False
    title, cut = _without(text, lambda t: _inline(t, _parse_inline(t)))
    return title.strip(), cut


def _without(text: str, visible: Callable[[str], _Found]) -> tuple[str, bool]:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "\ufffd")    # as the parser does
    try:
        keep, spans = visible(text)
    except Exception as e:      # whatever the parser trips over must not let the comment through
        log.warning("markdown could not be parsed, so it is cut at its first comment: %s", type(e).__name__)
        return text[:text.index(OPEN)], True
    ends = dict(spans)
    out, at, cut = [], 0, False
    for match in _OPENS.finditer(text):
        start = match.start()
        if start < at or start in keep:
            continue
        out.append(text[at:start])
        cut |= start not in ends
        at = ends.get(start) or _end(text, start)
    return "".join(out) + text[at:], cut


def _end(text: str, start: int) -> int:
    """Where a comment ends in HTML. "<!-->" and "<!--->" are whole ones. One never closed hides the rest."""
    end = text.find(CLOSE, start + 2)
    return len(text) if end < 0 else end + len(CLOSE)


# The places of "<!--" that are visible, and the (start, end) of what is certainly not shown.
_Found = tuple[set[int], list[tuple[int, int]]]


def _document(text: str) -> _Found:
    if text.count("\n") > MAX_LINES:
        return set(), []
    starts = [0, *accumulate(len(line) + 1 for line in text.split("\n"))]
    keep: set[int] = set()
    spans: list[tuple[int, int]] = []
    in_table, at = False, 0
    for token in _BLOCKS.parse(text):
        if token.type in ("table_open", "table_close"):
            in_table = token.type == "table_open"
            if in_table:
                table = starts[token.map[0]], starts[token.map[1]]
                at = table[0]
        if token.type in ("fence", "code_block"):
            first = token.map[0] + (token.type == "fence")      # what follows the ``` is not shown
            if OPEN in token.content:
                keep |= {m.start() for m in _OPENS.finditer(text, starts[first], starts[token.map[1]])}
            if first > token.map[0]:
                line_end = starts[first] - 1
                spans += [(m.start(), line_end) for m in _OPENS.finditer(text, starts[first - 1], line_end)]
        elif token.type == "html_block":
            end = 0
            for m in _OPENS.finditer(text, starts[token.map[0]], starts[token.map[1]]):
                if m.start() >= end:        # not inside the one before
                    end = _end(text, m.start())
                    spans.append((m.start(), end))
        elif token.type == "inline":
            if in_table:        # a cell; the parser gives no better place than the table
                place = text.find(token.content, at, table[1])
                if place < 0:
                    continue        # it changed the cell, so its comments are unaccounted for
                at = place + len(token.content)
                offsets = [(0, place)]
            elif OPEN in token.content:
                offsets = _offsets(text, starts, token)
            if OPEN in token.content and len(token.content) <= MAX_INLINE:
                visible, comments = _inline(token.content, _parse_inline(token.content))
                keep |= {_source(offsets, i) for i in visible}
                spans += [(_source(offsets, a), _source(offsets, b - 1) + 1) for a, b in comments]
    return keep, spans


def _offsets(text: str, starts: list[int], token: Token) -> list[tuple[int, int]]:
    """(place in the token's content, place in the text) of each of its lines."""
    out, inside = [], 0
    for n, line in enumerate(token.content.split("\n"), token.map[0]):
        # Quote marks, list marks and indentation come before the line, so it is the last match. Its own
        # indentation may be spaces that the parser made of a tab.
        bare = line.lstrip(" \t")
        place = text.rfind(bare, starts[n], starts[n + 1])
        if place < 0:
            raise _Unsure
        out.append((inside, place - (len(line) - len(bare))))
        inside += len(line) + 1
    return out


def _source(offsets: list[tuple[int, int]], i: int) -> int:
    inside, place = offsets[bisect_right(offsets, (i, float("inf"))) - 1]
    return place + i - inside


def _comment(state: StateInline, silent: bool) -> bool:
    if not state.src.startswith(OPEN, state.pos):
        return False
    end = _end(state.src, state.pos)
    if end == len(state.src) and not state.src.endswith(CLOSE):
        return False        # never closed, so a paragraph shows it as text
    if not silent:
        token = state.push("comment", "", 0)
        token.meta = {"src": state.src, "span": (state.pos, end)}
    state.pos = end
    return True


_BLOCKS = MarkdownIt("commonmark").enable("table").disable("inline")
_INLINE = MarkdownIt("commonmark")
_INLINE.inline.ruler.before("html_inline", "comment", _comment)


def _parse_inline(content: str) -> list[Token]:
    tokens: list[Token] = []
    _INLINE.inline.parse(content, _INLINE, {}, tokens)
    return tokens


def _inline(content: str, tokens: list[Token]) -> _Found:
    comments, in_code = [], 0
    for token in _all(tokens):
        if token.type == "comment":
            if token.meta["src"] != content:        # inside the description of an image
                return set(), []
            comments.append(token.meta["span"])
        elif token.type == "code_inline":
            in_code += token.content.count(OPEN)
        elif OPEN in str(token.attrs) or token.type == "html_inline" and OPEN in token.content:
            return set(), []        # in a tag or a link target, where it is not shown
    ends = dict(comments)
    keep, hidden_to = set(), 0
    for start in (m.start() for m in _OPENS.finditer(content)):
        if start in ends:
            hidden_to = ends[start]
        elif start >= hidden_to:
            keep.add(start)
    # Each of these must be in code, escaped, or never closed. Otherwise the parser gave up, as it does when
    # brackets are nested too deep.
    last = content.rfind(CLOSE)
    explained = {i for i in keep if last < i + 2 or _escaped(content, i)}
    return (keep, comments) if len(keep) - len(explained) <= in_code else (explained, comments)


def _escaped(content: str, i: int) -> bool:
    return (i - len(content[:i].rstrip("\\"))) % 2 == 1


def _all(tokens: list[Token]) -> Iterator[Token]:
    for token in tokens:
        yield token
        yield from _all(token.children or [])
