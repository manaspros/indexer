"""The synthetic company as its source tools see it. See SPEC.md for the access rules.

The generator writes these records and lowers them to SyncBatch objects for the product. The answer key
reads only these records, so a mistake in lowering or in the product shows up as a disagreement.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal

from ..models import Change, Grant, Item, Link, SyncBatch


@dataclass(frozen=True)
class Account:
    """One login in one source. Accounts are joined into a person only by an equal, verified email."""
    id: str                     # "slack:user:U1"
    source: str
    name: str
    email: str | None
    email_verified: bool
    # external: someone in a shared channel, or an outside collaborator
    kind: Literal["member", "guest", "external"] = "member"
    active: bool = True


@dataclass(frozen=True)
class Team:
    """A GitHub team. A repository granted to a team is readable by that team and every team below it."""
    id: str                     # "github:team:3"
    source: str
    name: str
    members: frozenset[str]
    parent: str | None = None


@dataclass(frozen=True)
class Place:
    """A Slack channel or direct message, a Linear team, or a GitHub repository."""
    id: str
    source: str
    kind: Literal["channel", "dm", "team", "repo"]
    name: str
    private: bool
    people: frozenset[str] = frozenset()    # account ids: channel or team members, direct collaborators
    teams: frozenset[str] = frozenset()     # GitHub teams granted access
    readers_known: bool = True              # False: the source would not return the full reader list


@dataclass(frozen=True)
class Record:
    """One item where it lives in the source. A reply has `parent` set and is read with its parent."""
    item: Item                  # item.container_id is the product's view; the answer key ignores it
    place: str
    parent: str | None = None
    shared_with: frozenset[str] = frozenset()   # Linear: accounts this single issue is shared with
    canary: str = ""            # one token, unique, near the start of the body
    tail_canary: str = ""       # one token near the end of a long body, else ""
    rare: str = ""              # one invented word used by this item only
    fact: str = ""              # the secret value, such as "4.7 million euros"
    question: str = ""          # asks for the fact without using the canary or the rare word


@dataclass(frozen=True)
class World:
    """The company at one moment, keyed by id."""
    accounts: dict[str, Account] = field(default_factory=dict)
    teams: dict[str, Team] = field(default_factory=dict)
    places: dict[str, Place] = field(default_factory=dict)
    records: dict[str, Record] = field(default_factory=dict)
    links: tuple[Link, ...] = ()
    changes: tuple[Change, ...] = ()


Entry = Account | Team | Place | Record


@dataclass(frozen=True)
class Event:
    """One change at a source: records replaced or removed, and the batch a connector would send for it."""
    seq: int
    at: datetime
    source: str
    kind: str
    puts: tuple[Entry, ...] = ()
    deletes: tuple[str, ...] = ()           # place or item ids
    batch: SyncBatch = field(kw_only=True)


@dataclass(frozen=True)
class Identity:
    """Who is asking: a person signed in with an email, or an agent holding a grant from that person."""
    id: str
    email: str
    grant: Grant | None = None              # None: the person, unrestricted
    session_sources: frozenset[str] | None = None


@dataclass(frozen=True)
class Org:
    """A generated company: its first state, the batches that load it, then a log of events."""
    seed: int
    size: str
    start: World
    batches: tuple[SyncBatch, ...]
    events: tuple[Event, ...]
    people: tuple[Identity, ...]            # every person, with no grant


def advance(world: World, event: Event) -> World:
    """The company after one event. Deleting a place or a parent item removes what is inside it."""
    accounts, teams = dict(world.accounts), dict(world.teams)
    places, records = dict(world.places), dict(world.records)
    for entry in event.puts:
        if isinstance(entry, Account):
            accounts[entry.id] = entry
        elif isinstance(entry, Team):
            teams[entry.id] = entry
        elif isinstance(entry, Place):
            places[entry.id] = entry
        else:
            records[entry.item.id] = entry
    gone = set(event.deletes)
    for entry_id in gone:
        places.pop(entry_id, None)
    records = {i: r for i, r in records.items() if not ({i, r.place, r.parent} & gone)}
    return replace(world, accounts=accounts, teams=teams, places=places, records=records)


def advance_all(world: World, events: Iterable[Event]) -> World:
    for event in events:
        world = advance(world, event)
    return world
