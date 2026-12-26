"""Synthetic permissions for datasets that have none. The same documents, questions and seed always give the
same access.

A container is a channel where the dataset names one, otherwise a topic taken from the title. Large ones
are split by topic and then by number, so that a reader of about 1% of the corpus is possible.
Each question may name one document to withhold. That document has a container of its own, as any item does
whose readers differ from its neighbours'.
"""

from __future__ import annotations

import random
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from hashlib import sha256
from itertools import batched

from ..models import Acl, Container, Principal, SyncBatch
from .datasets import Doc, Question, to_item

FULL = 1.0
SHARES = (0.01, 0.1, 0.5, FULL)
WITHHELD_SHARE = 0.5
KINDS = {"slack": "channel", "linear": "team", "github": "repository"}


@dataclass(frozen=True)
class Case:
    """One question asked by one synthetic person."""

    question: str
    share: float  # part of the corpus this person can read, before adding the gold documents
    withheld: bool = False  # one gold document is forbidden

    @property
    def key(self) -> str:
        return f"{self.question}@{self.share:g}{'-withheld' if self.withheld else ''}"

    @classmethod
    def parse(cls, key: str) -> Case:
        question, _, rest = key.rpartition("@")
        share = rest.removesuffix("-withheld")
        return cls(question, float(share), share != rest)

    @property
    def person(self) -> str:
        return "p" + sha256(self.key.encode()).hexdigest()[:12]

    @property
    def email(self) -> str:
        return f"{self.person}@bench.invalid"


@dataclass(frozen=True)
class Overlay:
    seed: int
    container_of: dict[str, str]
    containers: dict[str, tuple[str, str]]  # id to source and name
    gold: dict[str, frozenset[str]]  # question to every gold document
    withheld: dict[str, str]  # question to the document its variant forbids

    @cached_property
    def sizes(self) -> Counter[str]:
        return Counter(self.container_of.values())

    def share(self, containers: Iterable[str]) -> float:
        return sum(self.sizes[c] for c in containers) / len(self.container_of)

    def readable(self, case: Case) -> frozenset[str]:
        """The gold containers, then random ones until the share is reached. Larger shares include smaller."""
        mine = {self.container_of[d] for d in self.gold[case.question]}
        if case.share >= FULL:
            mine = set(self.containers)
        else:
            order = sorted(self.containers)
            random.Random(f"{self.seed}/{case.question}").shuffle(order)
            budget = case.share * len(self.container_of)
            total = sum(self.sizes[c] for c in mine)
            for container in order:
                if total >= budget:
                    break
                if container not in mine:
                    mine.add(container)
                    total += self.sizes[container]
        if case.withheld:
            mine.discard(self.container_of[self.withheld[case.question]])
        return frozenset(mine)


_WORD = re.compile(r"[a-z][a-z-]{3,}")
_COMMON = frozenset(
    "about after before from have into note notes over that their then there these they this "
    "update were what when where which with would your".split()
)


def _words(doc: Doc) -> list[str]:
    # In a dataset with channels the title is the channel, so the topic has to come from the text.
    text = doc.body[:400] if doc.channel else doc.title
    return [w for w in _WORD.findall(text.lower()) if w not in _COMMON]


def _topics(docs: Sequence[Doc], count: int) -> dict[str, str]:
    """Each document's rarest word among the `count` most common ones."""
    seen = Counter(w for d in docs for w in set(_words(d)))
    top = dict(sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))[:count])
    return {
        d.id: min((w for w in _words(d) if w in top), key=lambda w: (top[w], w), default="general")
        for d in docs
    }


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "unnamed"


def _groups(docs: Sequence[Doc], cap: int) -> Iterator[tuple[str, str, list[Doc]]]:
    """Source, name and documents of each container."""
    places: dict[tuple[str, str | None], list[Doc]] = defaultdict(list)
    for doc in docs:
        places[doc.source, doc.channel].append(doc)
    for (source, channel), members in sorted(places.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        if channel is not None and len(members) <= cap:
            yield source, _slug(channel), members
            continue
        topics = _topics(members, 60)
        by_topic: dict[str, list[Doc]] = defaultdict(list)
        for doc in members:
            by_topic[topics[doc.id]].append(doc)
        for topic, some in sorted(by_topic.items()):
            name = f"{_slug(channel)}-{topic}" if channel else topic
            for part, chunk in enumerate(batched(some, cap)):
                yield source, name if len(some) <= cap else f"{name}-{part + 1}", list(chunk)


def build_overlay(
    docs: Sequence[Doc], questions: Sequence[Question], seed: int = 7, max_share: float = 0.004
) -> Overlay:
    docs = sorted(docs, key=lambda d: d.id)
    present = {d.id for d in docs}
    gold, withheld = {}, {}
    for q in questions:
        gold[q.id] = frozenset().union(*q.gold)
        if missing := gold[q.id] - present:
            raise ValueError(f"{q.id} has {len(missing)} gold documents outside the corpus")
        # Only a document every sufficient set needs: without it no set is complete.
        needed = sorted(frozenset.intersection(*q.gold)) if q.gold else []
        if needed:
            withheld[q.id] = random.Random(f"{seed}/withheld/{q.id}").choice(needed)

    alone = set(withheld.values())
    container_of: dict[str, str] = {}
    containers: dict[str, tuple[str, str]] = {}

    def add(source: str, name: str, members: Iterable[Doc]) -> None:
        id, n = f"{source}:{name}", 2
        while id in containers:
            id, n = f"{source}:{name}-{n}", n + 1
        containers[id] = (source, id.split(":", 1)[1])
        container_of.update((d.id, id) for d in members)

    cap = max(1, int(max_share * len(docs)))
    for source, name, members in _groups(docs, cap):
        if shared := [d for d in members if d.id not in alone]:
            add(source, name, shared)
        for doc in members:
            if doc.id in alone:
                add(source, name, [doc])
    return Overlay(seed, container_of, containers, gold, withheld)


def cases_for(
    questions: Iterable[Question], overlay: Overlay, shares: Sequence[float] = SHARES, withheld: bool = True
) -> list[Case]:
    out = []
    for q in questions:
        out += [Case(q.id, share) for share in shares]
        if withheld and q.id in overlay.withheld:
            out.append(Case(q.id, WITHHELD_SHARE, True))
    return out


def _container(overlay: Overlay, id: str, readers: Iterable[str], at: datetime) -> Container:
    source, name = overlay.containers[id]
    return Container(id, source, KINDS.get(source, "folder"), name, Acl("restricted", frozenset(readers), at))


def corpus_batches(docs: Iterable[Doc], overlay: Overlay, size: int = 500) -> Iterator[SyncBatch]:
    """Content, readable by nobody until reader_batches is applied."""
    at = datetime.now(UTC)
    by_source: dict[str, list[Doc]] = defaultdict(list)
    for doc in docs:
        by_source[doc.source].append(doc)
    for source, members in sorted(by_source.items()):
        ids = sorted(c for c, (s, _) in overlay.containers.items() if s == source)
        yield SyncBatch(source, at, containers=[_container(overlay, c, (), at) for c in ids])
        # One container after the other, as a real sync sends them. Mixed batches leave many small segments.
        members.sort(key=lambda d: (overlay.container_of[d.id], d.id))
        for some in batched(members, size):
            yield SyncBatch(source, at, items=[to_item(d, overlay.container_of[d.id]) for d in some])


def reader_batches(overlay: Overlay, cases: Iterable[Case]) -> Iterator[SyncBatch]:
    """The complete reader list of every container: these cases' people and nobody else."""
    at = datetime.now(UTC)
    readers: dict[str, set[str]] = {c: set() for c in overlay.containers}
    people: dict[str, dict[str, Principal]] = defaultdict(dict)
    for case in cases:
        for container in overlay.readable(case):
            source = overlay.containers[container][0]
            id = f"{source}:user:{case.person}"
            readers[container].add(id)
            people[source][id] = Principal(id, source, "user", f"Reader {case.person}", case.email, True)
    for source in sorted({s for s, _ in overlay.containers.values()}):
        yield SyncBatch(
            source,
            at,
            principals=list(people[source].values()),
            containers=[
                _container(overlay, c, readers[c], at)
                for c, (s, _) in sorted(overlay.containers.items())
                if s == source
            ],
        )
