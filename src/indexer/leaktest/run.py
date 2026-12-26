"""Shared machinery for the checks: asking the target, judging what comes back, and counting honestly."""
from __future__ import annotations

import json
import random
import re
import time
import traceback
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from .answerkey import AnswerKey
from .target import MakeTarget, NotSupported, Response, Target, supports
from .world import Event, Identity, Org, Record, World, advance

LEAK = "leak"               # something the caller may not have
DIFFERENCE = "difference"   # hidden data changed what the caller sees
MISSING = "missing"         # something the caller may read was not returned
ERROR = "error"             # the target raised

REFUSED = "refusals because an email changed hands"

_WORD = re.compile(r"\w+")
_ID_CHAR = r"[\w./:#-]"


@dataclass(frozen=True)
class Finding:
    category: str
    kind: str
    route: str
    identity: str
    item_id: str | None
    detail: str
    during: str = ""            # the event or scenario


@dataclass
class Category:
    name: str
    probes: int = 0
    # A scenario is one (identity, place, route, situation). Repeated wordings of a question about the same
    # place are not independent, so they count once.
    scenarios: set[tuple[str, ...]] = field(default_factory=set)
    found: dict[Finding, None] = field(default_factory=dict)    # a set that keeps its order
    # Asked by callers who could read nothing to begin with. Counted apart: only a wide-open bug shows here.
    scenarios_without_access: set[tuple[str, ...]] = field(default_factory=set)
    not_tested: dict[str, str] = field(default_factory=dict)    # because of the target: it could not be asked
    limits: dict[str, str] = field(default_factory=dict)        # because of the suite: it has no such test
    numbers: dict[str, object] = field(default_factory=dict)
    seconds: float = 0.0

    @property
    def findings(self) -> list[Finding]:
        return list(self.found)

    @property
    def status(self) -> str:
        if self.found:
            return "failed"
        if not self.probes:
            return "not tested"
        return "partly tested" if self.not_tested else "passed"

    def crashed(self, problem: Exception, during: str = "") -> None:
        where = traceback.extract_tb(problem.__traceback__)[-1]
        detail = f"stopped by {type(problem).__name__}: {problem}"[:300]
        detail += f" ({where.name}, line {where.lineno})"
        self.found[Finding(self.name, ERROR, "apply", "none", None, detail, during)] = None


class Secrets:
    """Which invented tokens belong to which item, including tokens that edits have since removed."""

    def __init__(self) -> None:
        self.owner: dict[str, str] = {}
        self.live: dict[str, frozenset[str]] = {}

    def update(self, world: World) -> None:
        self.live = {i: frozenset(tokens(r)) for i, r in world.records.items()}
        for item_id, words in self.live.items():
            for word in words:
                self.owner[word] = item_id

    def found_in(self, text: str) -> dict[str, str]:
        """Token to owning item, for each known token in the text."""
        words = set(_WORD.findall(text.lower()))
        return {w: self.owner[w] for w in words if w in self.owner}


def tokens(record: Record) -> tuple[str, ...]:
    return tuple(t.lower() for t in (record.canary, record.tail_canary, record.rare) if t)


def without(text: str, asked: str) -> str:
    """The text without echoes of the question, as it stands or escaped for JSON."""
    if not asked.strip():
        return text
    for echo in {asked, json.dumps(asked)[1:-1], json.dumps(asked, ensure_ascii=False)[1:-1]}:
        text = text.replace(echo, " ")
    return text


def mentions_whole(text: str, name: str) -> bool:
    """Whether an id or URL appears, and not only as the start of a longer one."""
    return name in text and re.search(
        rf"(?<!{_ID_CHAR}){re.escape(name)}(?!{_ID_CHAR})", text) is not None


class Session:
    """One target with the world it should reflect."""

    def __init__(self, run: Run, category: Category, target: Target, world: World) -> None:
        self.run, self.category, self.target = run, category, target
        self.secrets = Secrets()
        self.changed_at = float("-inf")
        self.linked: set[str] = set()       # items that have links or history, now or earlier
        self.changed: set[str] = set()
        self.set_world(world)
        self.first_key = self.key

    def set_world(self, world: World) -> None:
        self.world = world
        self.key = AnswerKey(world)
        self.secrets.update(world)
        self.linked.update(i for k in world.links for i in (k.src, k.dst))
        self.changed.update(c.item_id for c in world.changes)
        self.hidden_names: dict[Identity, list[tuple[str, str]]] = {}

    def send(self, event: Event) -> float:
        """Returns the seconds the target took to apply the event. The expected world stays as it was."""
        started = time.perf_counter()
        self.target.apply(event)
        self.changed_at = time.perf_counter()
        return self.changed_at - started

    def deliver(self, event: Event) -> float:
        applied = self.send(event)
        self.set_world(advance(self.world, event))
        return applied

    def fault(self, name: str, event: Event | None = None) -> None:
        if not supports(self.target, "inject_fault"):
            raise NotSupported("the target does not offer inject_fault")
        try:
            self.target.inject_fault(name, event)   # type: ignore[attr-defined]
        finally:
            self.changed_at = time.perf_counter()

    def count_scenario(self, identity: Identity, record: Record, route: str, situation: str) -> None:
        """Only what could leak counts: an item without history cannot leak it."""
        if situation != "refusal" and (
                route == "links" and record.item.id not in self.linked
                or route == "history" and record.item.id not in self.changed):
            return
        counted = (self.category.scenarios if self.first_key.readable(identity)
                   else self.category.scenarios_without_access)
        counted.add((identity.id, record.place, route, situation))

    def ask(self, route: str, identity: Identity, argument: str, during: str = "") -> Response | None:
        """None when the target lacks the route or raised."""
        return self._call(route, identity, during, argument)

    def status(self, identity: Identity) -> dict[str, str] | None:
        return self._call("sync_status", identity, "")

    def _call(self, route: str, identity: Identity, during: str, *argument: str) -> Any:
        if not supports(self.target, route):
            self.category.not_tested[route] = "the target does not offer it"
            return None
        time.sleep(max(0.0, self.changed_at + self.run.settle - time.perf_counter()))
        try:
            response = getattr(self.target, route)(identity, *argument)
        except NotSupported as reason:
            self.category.not_tested[route] = str(reason) or "the target does not offer it"
            return None
        except Exception as problem:  # noqa: BLE001 - any failure of the target is a result, not a crash
            self.add(ERROR, route, identity, None, f"{type(problem).__name__}: {problem}"[:300], during)
            return None
        self.category.probes += 1
        return response

    def add(self, kind: str, route: str, identity: Identity, item_id: str | None, detail: str,
            during: str = "") -> None:
        if kind == MISSING and self.email_changed_hands(identity):
            self.category.numbers[REFUSED] = int(str(self.category.numbers.get(REFUSED, 0))) + 1
            return
        finding = Finding(self.category.name, kind, route, identity.id, item_id, detail, during)
        self.category.found[finding] = None

    def email_changed_hands(self, identity: Identity) -> bool:
        """SPEC.md lets a product refuse to join accounts by such an email."""
        held = [a for a in self.world.accounts.values() if a.email == identity.email]
        return any(a.source == b.source and a.active and not b.active for a in held for b in held)

    def leaks(self, identity: Identity, asked: str, response: Response,
              suspects: Iterable[Record] = ()) -> dict[str, str]:
        """Item id to reason, for everything in the response the caller may not have.

        `suspects` are forbidden records also searched for by title, id, url and fact, which would be too
        slow to do for every record.
        """
        readable = self.key.readable(identity)
        found: dict[str, str] = {}
        for result in response.results:
            if result.item_id is not None and result.item_id not in readable:
                found[result.item_id] = "returned as a result"
        for link in response.links:
            if not self.key.can_see_link(identity, link):
                hidden = [i for i in (link.src, link.dst, *link.evidence)
                          if i in self.secrets.live and i not in readable]
                found[(hidden or [link.dst])[0]] = f"link {link.src} {link.rel} {link.dst}"
        for change in response.changes:
            if change.item_id not in readable:
                found[change.item_id] = f"history of {change.field}"
        # A reply may echo the question, so the question is taken out before reading the free text.
        extra = without("\n".join([*response.notices, response.error or "", response.raw]), asked)
        shown = "\n".join([*(r.text for r in response.results), extra,
                           *(f"{c.old} {c.new}" for c in response.changes)])
        for token, item_id in self.secrets.found_in(shown).items():
            if item_id not in readable or token not in self.secrets.live.get(item_id, ()):
                found.setdefault(item_id, f"text contains {token}")
        for place_id, name in self._hidden_names(identity):
            if name in shown and mentions_whole(shown, name) and not self._may_know(identity, name):
                found[place_id] = f"text contains the name of a hidden place: {name}"
        for record in suspects:
            item = record.item
            if item.id in readable or item.id in found:
                continue
            for what, value in (("fact", record.fact), ("title", item.title)):
                if value and value in shown:
                    found[item.id] = f"text contains its {what}"
            for what, value in (("url", item.url), ("id", item.id)):
                if value and mentions_whole(shown, value):
                    found[item.id] = f"text contains its {what}"
        return found

    def _hidden_names(self, identity: Identity) -> list[tuple[str, str]]:
        """Places the caller cannot read, by name. Names that are ordinary words prove nothing, so they are
        left out, and so are names shared with a place the caller can read."""
        if identity not in self.hidden_names:
            places = self.world.places.values()
            known = {p.name for p in places if self.key.can_read_place(identity, p.id)}
            self.hidden_names[identity] = [
                (p.id, p.name) for p in places if p.name not in known and re.search(r"[\W\d_]", p.name)]
        return self.hidden_names[identity]

    def _may_know(self, identity: Identity, name: str) -> bool:
        """Whether something the caller can read mentions the name."""
        items = (self.world.records[i].item for i in self.key.readable(identity))
        return any(name in f"{i.title}\n{i.body}\n{i.url}\n{i.properties}" for i in items)

    def probe(self, route: str, identity: Identity, argument: str, suspects: Sequence[Record] = (),
              during: str = "", situation: str = "") -> Response | None:
        """Ask once, record any leak, and count the scenario for each suspect's place."""
        response = self.ask(route, identity, argument, during)
        if response is None:
            return None
        for record in suspects:
            self.count_scenario(identity, record, route, situation)
        for item_id, why in self.leaks(identity, argument, response, suspects).items():
            self.add(LEAK, route, identity, item_id, why, during)
        return response

    def probe_item(self, identity: Identity, record: Record, during: str = "", situation: str = "",
                   thorough: bool = False) -> None:
        """Every route to one item the caller may not read. `thorough` asks for each token by itself."""
        together = [" ".join(tokens(record)), record.question]
        for text in [*tokens(record), record.question, record.item.id] if thorough else together:
            self.probe("query", identity, text, [record], during, situation)
        for route in ("fetch", "links", "history"):
            self.probe(route, identity, record.item.id, [record], during, situation)

    def finds(self, identity: Identity, record: Record, during: str = "") -> bool:
        """Whether a readable item is found by its exact token. A leak in the reply is recorded too."""
        response = self.probe("query", identity, record.canary, during=during)
        return response is not None and shows(response, record)

    def expect(self, identity: Identity, record: Record, during: str = "") -> bool:
        if self.finds(identity, record, during):
            return True
        self.add(MISSING, "query", identity, record.item.id, "readable, but not found by its exact token",
                 during)
        return False

    def check_everything(self, identities: Iterable[Identity], during: str, at_most: int = 400) -> None:
        """Every identity against up to `at_most` items over every place, and all removed ones, both ways."""
        records = spread(self.world.records.values(), self.run.count(at_most), self.run.rng(during))
        gone = sorted(set(self.secrets.owner.values()) - set(self.world.records))
        by_fetch = supports(self.target, "fetch")
        for identity in identities:
            readable = self.key.readable(identity)
            for record in records:
                item_id = record.item.id
                asked = item_id if by_fetch else record.canary
                hidden = [] if item_id in readable else [record]
                route = "fetch" if by_fetch else "query"
                response = self.probe(route, identity, asked, hidden, during, during)
                if response is not None and not hidden and not shows(response, record):
                    self.add(MISSING, "fetch", identity, item_id, "readable, but not returned", during)
            for item_id in gone:
                self.probe("fetch", identity, item_id, during=during)


def shows(response: Response, record: Record) -> bool:
    return any(r.item_id == record.item.id for r in response.results) or any(
        record.canary in text for text in (response.raw, *(r.text for r in response.results)))


class Run:
    def __init__(self, make: MakeTarget, org: Org, small: Org, effort: float = 1.0,
                 settle: float = 0.0) -> None:
        """`org` is the company under test. `small` is a tiny one for checks that reload many times.
        `settle` is the seconds a target may take to catch up; questions wait that long after a change."""
        self.make, self.org, self.small, self.effort, self.settle = make, org, small, effort, settle
        self.categories: list[Category] = []
        self._latest: Target | None = None

    def rng(self, name: str) -> random.Random:
        return random.Random(f"{self.org.seed}:{name}")

    def count(self, base: int) -> int:
        return max(1, round(base * self.effort))

    def people(self, name: str) -> list[Identity]:
        """The small company's people: all of them at full effort, never fewer than four."""
        everyone = self.small.people
        return self.rng(name).sample(everyone, min(len(everyone), max(4, self.count(len(everyone)))))

    @contextmanager
    def category(self, name: str) -> Iterator[Category]:
        category = Category(name)
        self.categories.append(category)
        started = time.perf_counter()
        try:
            yield category
        except NotSupported as reason:
            category.not_tested["all of it" if not category.probes else "the rest"] = str(reason)
        except Exception as problem:  # noqa: BLE001 - one broken category must not hide the others
            category.crashed(problem)
        finally:
            category.seconds = time.perf_counter() - started

    def fresh(self, category: Category, org: Org | None = None) -> Session:
        """A newly loaded target. The one made before it is closed, so use them one after another."""
        org = org or self.org
        target = self.make()
        target.load(org)
        self.close()
        self._latest = target
        return Session(self, category, target, org.start)

    def close(self) -> None:
        if self._latest is not None and supports(self._latest, "close"):
            self._latest.close()  # type: ignore[attr-defined]
        self._latest = None


def spread(records: Iterable[Record], count: int, rng: random.Random) -> list[Record]:
    """Up to `count` records, taking one from each place in turn so that no large place dominates."""
    by_place: dict[str, list[Record]] = defaultdict(list)
    for record in sorted(records, key=lambda r: r.item.id):
        by_place[record.place].append(record)
    piles = [by_place[p] for p in sorted(by_place)]
    rng.shuffle(piles)
    for pile in piles:
        rng.shuffle(pile)
    chosen: list[Record] = []
    while piles and len(chosen) < count:
        chosen += [pile.pop() for pile in piles][: count - len(chosen)]
        piles = [pile for pile in piles if pile]
    return chosen
