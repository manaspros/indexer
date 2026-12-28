"""(a) Indexer today: the product's own SQLite store and ScopedBM25, unchanged, with its own settings.

Only the index layer is timed: not the ranking steps above it (item diversity, neighbour boost, fusion).
Settings the harness adds: reader lists may be ten years old, so that a long run does not expire them.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from base import Doc, Hit, item_of

from indexer.lexical import ScopedBM25
from indexer.models import Acl, Caller, Container, Grant, Principal, Scope, SyncBatch
from indexer.store import LOG_LIFETIME, SqliteStore

SETTINGS = {"store": "SqliteStore defaults: WAL, synchronous=NORMAL, cache 64 MB, mmap 2 GB, secure_delete",
            "index": "ScopedBM25(k1=0.9, b=0.4)", "max_reader_list_age": "3650 days (harness only)",
            "write_batch": "the harness's batch of documents per transaction",
            "settle": "ScopedBM25.compact, container by container"}


def _name(container: int) -> str:
    return f"erb:c:{container}"


class SqliteDesign:
    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        age = timedelta(days=3650)
        self.index = ScopedBM25()
        self._path = folder / "index.db"
        self.store = SqliteStore(self._path, [self.index], max_age_restricted=age,
                                 max_age_members=age)
        self._people: dict[str, str] = {}
        with_readers = self.store.read()
        self._members: dict[str, set[str]] = {
            id: set() for (id,) in with_readers.execute("SELECT id FROM containers")}
        for principal, container in with_readers.execute("SELECT * FROM acl_principals"):
            self._members[container].add(principal)
        with_readers.close()

    # --- writing ------------------------------------------------------------------------------------

    def _container(self, name: str) -> Container:
        acl = Acl("restricted", frozenset(self._members[name]), datetime.now(UTC))
        return Container(name, "erb", "folder", name.replace("erb:c:", "c"), acl)

    def _apply(self, **content) -> None:
        self.store.apply(SyncBatch("erb", datetime.now(UTC), **content))

    def _put(self, docs: Sequence[Doc]) -> None:
        new = {_name(d.container) for d in docs} - self._members.keys()
        self._members.update({name: set() for name in new})
        now = datetime.now(UTC)
        self._apply(containers=[self._container(n) for n in sorted(new)],
                    items=[item_of(d, now) for d in docs])

    def load(self, batches: Iterable[Sequence[Doc]]) -> None:
        for batch in batches:
            self._put(batch)

    def update(self, docs: Sequence[Doc]) -> None:
        self._put(docs)

    def remove(self, item: str) -> None:
        self._apply(deleted_items=[item])

    def _set_members(self, reader: str, containers: Collection[int], member: bool) -> None:
        principal = f"erb:user:{reader}"
        names = [_name(c) for c in containers]
        for name in names:
            readers = self._members.setdefault(name, set())
            (readers.add if member else readers.discard)(principal)
        user = Principal(principal, "erb", "user", reader, f"{reader}@example.invalid", True)
        self._apply(principals=[user], containers=[self._container(n) for n in names])

    def grant(self, reader: str, containers: Collection[int]) -> None:
        self._set_members(reader, containers, True)

    def revoke(self, reader: str, container: int) -> None:
        self._set_members(reader, [container], False)

    def settle(self) -> None:
        """ScopedBM25's optional compaction, a container at a time. The product does not run it by itself."""
        db = sqlite3.connect(self._path, isolation_level=None, timeout=30)
        try:
            for name in sorted(self._members):
                db.execute("BEGIN IMMEDIATE")
                self.index.compact(db, name)
                db.execute("COMMIT")
        finally:
            db.close()

    # --- reading ------------------------------------------------------------------------------------

    def readable(self, reader: str) -> frozenset[int]:
        if reader not in self._people:
            self._people[reader] = self.store.person_for_email(f"{reader}@example.invalid")
        caller = Caller(self._people[reader], Grant(private=True))
        return frozenset(int(c.rpartition(":")[2]) for c in self.store.resolve_scope(caller).containers)

    def _scope(self, containers: Collection[int]) -> Scope:
        return Scope(Caller("harness"), frozenset(map(_name, containers)), 0)

    def search(self, query: str, containers: Collection[int], limit: int) -> list[Hit]:
        db = self.store.read()
        try:
            hits = self.index.search(db, self._scope(containers), query, limit)
        finally:
            db.close()
        return [Hit(h.chunk_id, h.item_id, h.score) for h in hits]

    def read(self, passages: Sequence[object], containers: Collection[int]) -> dict[object, str]:
        chunks = self.store.chunks(self._scope(containers), list(passages))
        return {id: f"{c.prefix}\n{c.text}" for id, c in chunks.items()}

    def purge_steps(self) -> list:
        return [("the store's own emptying of its log, about 30 s later",
                 lambda: time.sleep(LOG_LIFETIME + 3))]

    def close(self) -> None:
        self.store.close()
