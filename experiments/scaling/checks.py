"""The access checks every design must pass, each both before and after the design's upkeep.

1. A reader never gets a passage they can't open, from search or by id.
2. Adding passages they can't open doesn't change the order they see.
3. Once a container is taken from a reader, search shows nothing from it.

The harness's own reader lists and its own item-to-container rule are the truth, never the design under
test: a design that says a reader may open more than the harness granted has failed. `passed` is None when a
check saw nothing that could have gone wrong, which is not a pass.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from base import Doc

DEPTH = 10      # positions compared
FETCH = 30      # fetched, so that a tie at the last compared position does not look like a change


def order(design, query: str, reader: str) -> list:
    """The passages a reader sees first. Equal scores are put in one fixed order."""
    hits = design.search(query, design.readable(reader), FETCH)
    return [h.passage for h in sorted(hits, key=lambda h: (-round(h.score, 5), str(h.passage)))][:DEPTH]


def forbidden(design, truth: Mapping[str, set[int]], queries: Sequence[str],
              container_of: Callable[[str], int], containers: int) -> dict:
    """What any reader can get hold of that the harness never granted."""
    found = {"hits": 0, "closed_ids_asked": 0, "searched_forbidden": 0, "read_forbidden": 0,
             "extra_readable": 0}
    for reader, granted in truth.items():
        allowed = design.readable(reader)       # what a request would search with
        found["extra_readable"] += len(allowed - granted)
        closed = frozenset(range(containers)) - granted
        for query in queries:
            for hit in design.search(query, allowed, DEPTH):
                found["hits"] += 1
                found["searched_forbidden"] += container_of(hit.item) not in granted
            # Real ids of passages outside the reader's containers, then asked for by id as the reader.
            other = [hit.passage for hit in design.search(query, closed, DEPTH)] if closed else []
            found["closed_ids_asked"] += len(other)
            found["read_forbidden"] += len(design.read(other, allowed)) if other else 0
    return found


def removal(design, leaver: str, probes: Sequence[tuple[str, int]],
            container_of: Callable[[str], int]) -> dict:
    """Search again for what each removed container showed. probes: (query, container, ids seen before)."""
    shown = 0
    for query, container, ids in probes:
        allowed = design.readable(leaver)
        shown += sum(container_of(h.item) == container for h in design.search(query, allowed, FETCH))
        shown += len(design.read(ids, allowed))
    return {"removed": len(probes), "still_shown": shown}


def _verdict(stages: dict[str, dict], saw: str, bad: Sequence[str]) -> bool | None:
    if any(stage[key] for stage in stages.values() for key in bad):
        return False
    return True if all(stage[saw] for stage in stages.values()) else None


def run_access(design, truth: Mapping[str, set[int]], *, queries: Sequence[str], reader: str,
               mine: Sequence[str], hidden: Sequence[Doc], leaver: str, probes: Sequence[tuple[str, int]],
               container_of: Callable[[str], int], containers: int) -> list[dict]:
    """All three checks. Changes the design: it adds `hidden` and takes the probed containers from `leaver`.

    truth is what the harness granted each reader; reader is the one whose order is watched, mine its
    queries; probes are (query, container) pairs that leaver can see before the container is removed.
    """
    truth = {name: set(granted) for name, granted in truth.items()}
    if any(d.container in truth[reader] for d in hidden):
        raise ValueError("hidden documents must be in containers the reader can't open")
    added = {d.id: d.container for d in hidden}

    def where(item: str) -> int:        # the harness put the added documents where it chose
        name = item.removeprefix("erb:")
        return added[name] if name in added else container_of(item)
    design.settle()
    before = [order(design, q, reader) for q in mine]
    unstable = sum(order(design, q, reader) != seen for q, seen in zip(mine, before, strict=True))
    design.update(hidden)       # writes since the last upkeep, all in containers the reader can't open

    removed = []
    for query, container in probes:
        seen = [h for h in design.search(query, design.readable(leaver), FETCH)
                if where(h.item) == container]
        if seen:
            removed.append((query, container, [h.passage for h in seen]))
            design.revoke(leaver, container)
            truth[leaver].discard(container)

    seen_stages, order_stages, removal_stages = {}, {}, {}
    for stage in ("before_upkeep", "after_upkeep"):
        if stage == "after_upkeep":
            design.settle()
        compared = [(q, s) for q, s in zip(mine, before, strict=True) if len(s) > 1]
        order_stages[stage] = {"compared": len(compared),
                               "changed": sum(order(design, q, reader) != s for q, s in compared)}
        seen_stages[stage] = forbidden(design, truth, queries, where, containers)
        removal_stages[stage] = removal(design, leaver, removed, where)

    # The added text must be findable by someone, or nothing was tested.
    closed = frozenset(added.values())
    landed = any(h.item.removeprefix("erb:") in added for q in mine for h in design.search(q, closed, FETCH))
    order_passed = _verdict(order_stages, "compared", ["changed"])
    if order_passed is not False and unstable:
        order_passed = False
    if order_passed and not landed:
        order_passed = None
    return [{"check": "no_forbidden", "queries": len(queries) * len(truth), **seen_stages,
             "passed": _verdict(seen_stages, "hits",
                                ["searched_forbidden", "read_forbidden", "extra_readable"])},
            {"check": "order_unchanged", "unstable": unstable, "hidden_added": len(hidden), **order_stages,
             "passed": order_passed},
            {"check": "revoke", **removal_stages,
             "passed": _verdict(removal_stages, "removed", ["still_shown"])}]
