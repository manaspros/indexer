"""The store that connector tests use. It keeps every record in plain dictionaries, easy to inspect, and gives
each batch to the real SqliteStore as well. Both must agree on what is stored and on who can open it."""
from __future__ import annotations

import sqlite3
import tempfile
import weakref
from collections.abc import Iterable
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from indexer.models import Caller, Change, Container, Grant, Item, Link, Principal, Scan, Scope, SyncBatch
from indexer.store import SqliteStore

FOREVER = timedelta(days=36500)     # tests of staleness belong to the store


def _close(real: SqliteStore, folder: tempfile.TemporaryDirectory) -> None:
    real.close()
    folder.cleanup()


class MiniStore:
    def __init__(self) -> None:
        self.containers: dict[str, Container] = {}
        self.principals: dict[str, Principal] = {}
        self.members: dict[str, list[str] | None] = {}
        self.items: dict[str, Item] = {}
        self.links: set[Link] = set()
        self.changes: set[Change] = set()
        self.cursor: str | None = None
        self.item_seen: dict = {}
        self.incarnations: dict[str, int] = {}
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(folder.name) / "store.db"
        self.real = SqliteStore(self.path, max_age_restricted=FOREVER, max_age_members=FOREVER)
        self.real._db.execute("PRAGMA synchronous = OFF")      # tests need no protection from power loss
        weakref.finalize(self, _close, self.real, folder)

    def run(self, batches: Iterable[SyncBatch]) -> MiniStore:
        for batch in batches:
            self.apply(batch)
        self.check()
        return self

    def check(self) -> None:
        """The real store holds the same containers and items."""
        with closing(sqlite3.connect(self.path)) as db:
            items = dict(db.execute("SELECT id, container_id FROM items"))
            containers = {i for (i,) in db.execute("SELECT id FROM containers")}
        assert items == {i.id: i.container_id for i in self.items.values()}
        assert containers == set(self.containers)

    def apply(self, b: SyncBatch) -> None:
        self.real.apply(replace(b, scans=[self._without_prefix(s) for s in b.scans]))
        assert self.real.rejected == ()
        for cid in b.deleted_containers:
            self._drop_container(cid)
        if b.all_containers is not None:
            for cid in set(self.containers) - b.all_containers:
                self._drop_container(cid)
        for iid in b.deleted_items:
            self._drop_item(iid)
        for scan in b.scans:
            for item in list(self.items.values()):
                counts = item.container_id == scan.container_id and self.item_seen[item.id] <= b.observed_at
                if scan.thread_id:
                    counts &= item.thread_id == scan.thread_id
                elif not scan.include_replies:
                    counts &= item.thread_id in (None, item.id)
                if scan.id_prefix:
                    counts &= item.id.startswith(scan.id_prefix)
                if scan.after:
                    counts &= item.created_at >= scan.after
                if scan.before:
                    counts &= item.created_at < scan.before
                if counts and item.id not in scan.ids:
                    self._drop_item(item.id)
        for c in b.containers:
            if c.id not in self.containers:
                self.incarnations[c.id] = self.incarnations.get(c.id, 0) + 1
            self.containers[c.id] = c
        self.principals |= {p.id: p for p in b.principals}
        self.members |= b.members
        for item in b.items:
            assert item.container_id in self.containers, "an item arrived before its container"
            assert item.created_at.tzinfo and item.updated_at.tzinfo
            self.links = {x for x in self.links if item.id not in x.evidence}
            self.items[item.id] = item
            self.item_seen[item.id] = b.observed_at
        for link in b.links:
            assert link.evidence and all(e in self.items for e in link.evidence)
            self.links.add(link)
        self.changes |= set(b.changes)
        if b.cursor is not None:
            self.cursor = b.cursor

    def _without_prefix(self, scan: Scan) -> Scan:
        """TEMPORARY: the real store does not know id_prefix yet. Say the same by listing the other items."""
        if not scan.id_prefix:
            return scan
        others = {i for i in self.items if not i.startswith(scan.id_prefix)}
        return replace(scan, ids=scan.ids | others, id_prefix=None)

    def incarnation(self, container_id: str) -> int | None:
        number = self.incarnations[container_id] if container_id in self.containers else None
        assert number == self.real.incarnation(container_id)
        return number

    def _drop_item(self, iid: str) -> None:
        self.items.pop(iid, None)
        self.links = {x for x in self.links if iid not in x.evidence}
        self.changes = {x for x in self.changes if x.item_id != iid}

    def _drop_container(self, cid: str) -> None:
        self.containers.pop(cid, None)
        for item in list(self.items.values()):
            if item.container_id == cid:
                self._drop_item(item.id)

    def scope(self, user: str) -> Scope:
        """What the real store lets this account read, with every private container granted."""
        if user not in self.principals:
            return Scope(Caller("unknown"), frozenset(), 0)
        person = self.real.person_of(user)
        if person is None:
            person = self.real.add_person(user, f"{user}@people.test")
            self.real.link_person(person, user)
        return self.real.resolve_scope(Caller(person, Grant(private=True)))

    def can_open(self, user: str, container_id: str) -> bool:
        answer = self._can_open(user, container_id)
        assert answer == (container_id in self.scope(user).containers), "the two stores disagree"
        return answer

    def _can_open(self, user: str, container_id: str) -> bool:
        c, p = self.containers.get(container_id), self.principals.get(user)
        if not c or not p or not p.active or not c.acl.complete:
            return False
        return (c.acl.mode == "members" and p.is_member) or self._in(user, c.acl.principals, set())

    def _in(self, user: str, principals: Iterable[str], seen: set[str]) -> bool:
        for p in principals:
            if p == user:
                return True
            if p not in seen:
                seen.add(p)
                if self._in(user, self.members.get(p) or (), seen):
                    return True
        return False

    def visible(self, user: str) -> set[str]:
        open_now = {c for c in self.containers if self.can_open(user, c)}
        ids = {i.id for i in self.items.values() if i.container_id in open_now}
        assert set(self.real.items(self.scope(user), list(self.items))) == ids
        return ids

    def visible_text(self, user: str) -> str:
        """Everything a reader could see on their items, to search for things that must not be there."""
        ids = self.visible(user)
        return repr([self.items[i] for i in sorted(ids)] + [c for c in self.changes if c.item_id in ids]
                    + [c.name for c in self.containers.values() if self.can_open(user, c.id)])

    def visible_links(self, user: str) -> set[tuple[str, str, str]]:
        ids = self.visible(user)
        scope = self.scope(user)
        links = {(x.src, x.rel, x.dst) for x in self.links
                 if set(x.evidence) <= ids and all(e in ids or e in self.principals for e in (x.src, x.dst))}
        assert {(x.src, x.rel, x.dst) for i in ids for x in self.real.links(scope, i)} == links
        return links
