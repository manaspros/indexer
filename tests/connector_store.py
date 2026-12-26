"""An in-memory store for connector tests, following the batch rules in models.py."""
from __future__ import annotations

from collections.abc import Iterable

from indexer.models import Change, Container, Item, Link, Principal, SyncBatch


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

    def run(self, batches: Iterable[SyncBatch]) -> MiniStore:
        for batch in batches:
            self.apply(batch)
        return self

    def apply(self, b: SyncBatch) -> None:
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

    def incarnation(self, container_id: str) -> int | None:
        return self.incarnations[container_id] if container_id in self.containers else None

    def _drop_item(self, iid: str) -> None:
        self.items.pop(iid, None)
        self.links = {x for x in self.links if iid not in x.evidence}
        self.changes = {x for x in self.changes if x.item_id != iid}

    def _drop_container(self, cid: str) -> None:
        self.containers.pop(cid, None)
        for item in list(self.items.values()):
            if item.container_id == cid:
                self._drop_item(item.id)

    def can_open(self, user: str, container_id: str) -> bool:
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
        return {i.id for i in self.items.values() if self.can_open(user, i.container_id)}

    def visible_text(self, user: str) -> str:
        """Everything a reader could see on their items, to search for things that must not be there."""
        ids = self.visible(user)
        return repr([self.items[i] for i in sorted(ids)] + [c for c in self.changes if c.item_id in ids]
                    + [c.name for c in self.containers.values() if self.can_open(user, c.id)])

    def visible_links(self, user: str) -> set[tuple[str, str, str]]:
        ids = self.visible(user)
        return {(x.src, x.rel, x.dst) for x in self.links
                if set(x.evidence) <= ids and all(e in ids or e in self.principals for e in (x.src, x.dst))}
