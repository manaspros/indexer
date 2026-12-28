"""The two access checks every design must pass.

1. A reader never gets a passage they can't open, from search or by id.
2. Adding passages they can't open doesn't change the order they see.

The harness decides which container an item is in, never the design under test. `passed` is None when a
check saw nothing that could have gone wrong, which is not a pass.
"""
from __future__ import annotations

from collections.abc import Callable, Collection, Sequence

from base import Doc

DEPTH = 10      # positions compared
FETCH = 30      # fetched, so that a tie at the last compared position does not look like a change


def check_no_forbidden(design, readers: Collection[str], queries: Sequence[str],
                       container_of: Callable[[str], int], containers: int = 2) -> dict:
    searched = read = hits = tried = 0
    for reader in readers:
        allowed = design.readable(reader)
        closed = frozenset(range(containers)) - allowed
        for query in queries:
            for hit in design.search(query, allowed, DEPTH):
                hits += 1
                searched += container_of(hit.item) not in allowed
            # Real ids of passages outside the reader's containers, then asked for by id as the reader.
            other = [hit.passage for hit in design.search(query, closed, DEPTH)] if closed else []
            tried += len(other)
            read += len(design.read(other, allowed)) if other else 0
    passed = None if not hits else not (searched or read)
    return {"passed": passed, "queries": len(queries) * len(readers), "hits": hits,
            "closed_ids_asked": tried, "searched_forbidden": searched, "read_forbidden": read}


def order(design, query: str, containers: frozenset[int]) -> list:
    """The passages a reader sees first. Equal scores are put in one fixed order."""
    hits = design.search(query, containers, FETCH)
    return [h.passage for h in sorted(hits, key=lambda h: (-round(h.score, 5), str(h.passage)))][:DEPTH]


def check_order_unchanged(design, reader: str, queries: Sequence[str], hidden: Sequence[Doc]) -> dict:
    allowed = design.readable(reader)
    if any(d.container in allowed for d in hidden):
        raise ValueError("hidden documents must be in containers the reader can't open")
    design.settle()
    before = [order(design, q, allowed) for q in queries]
    unstable = sum(order(design, q, allowed) != seen for q, seen in zip(queries, before, strict=True))
    design.update(hidden)
    design.settle()
    compared = changed = 0
    for query, seen in zip(queries, before, strict=True):
        if len(seen) > 1:
            compared += 1
            changed += order(design, query, allowed) != seen
    # The added text must be findable by someone, or nothing was tested.
    closed = frozenset(d.container for d in hidden)
    ids = {d.id for d in hidden}
    landed = any(h.item.removeprefix("erb:") in ids for q in queries for h in design.search(q, closed, FETCH))
    passed = None if not compared or not landed else not (changed or unstable)
    return {"passed": passed, "compared": compared, "changed": changed, "unstable": unstable,
            "hidden_added": len(hidden)}
