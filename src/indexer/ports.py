"""Interfaces between modules. Every read takes a Scope: there is no unscoped read to call by mistake."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Protocol

from .models import (
    AccessHealth,
    Caller,
    Change,
    Chunk,
    Filters,
    Hits,
    Item,
    Link,
    Person,
    Ref,
    Scope,
    SearchPage,
    SearchRequest,
    SyncBatch,
)


class ChunkIndex(Protocol):
    """A search index stored in the same SQLite file, updated inside the store's transaction.

    The store guarantees these tables, which an index may join but never write:
      items(id TEXT PRIMARY KEY, source, container_id, kind, updated_at REAL)   -- UTC epoch seconds
      chunks(id INTEGER PRIMARY KEY, item_id, container_id, ord, start, prefix, text)
    Both may have more columns. Rows exist before add() is called and until remove() has returned.
    The store calls remove() then add() when an item's kind, source, updated_at, container, title or body
    changes, so an index may copy those fields. Chunk ids are never reused.
    An index prefixes its own tables with its module name, such as lexical_.
    """

    def create(self, db: sqlite3.Connection) -> None: ...
    def remove(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None: ...
    def add(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None: ...

    def search(self, db: sqlite3.Connection, scope: Scope, query: str, limit: int,
               filters: Filters = Filters()) -> Hits:
        """Rank only chunks in scope.containers. Statistics must not depend on anything outside the scope."""
        ...


class RefExtractor(Protocol):
    """Finds references in an item's title, body and properties["linked_urls"]. Pure: no lookups.
    knowledge.py provides it; the store calls it inside apply() for new and changed items."""

    def __call__(self, item: Item) -> list[Ref]: ...


class Store(Protocol):
    def apply(self, batch: SyncBatch) -> None:
        """One transaction: removals and restrictions, then grants, then content and index updates."""
        ...

    def cursor(self, source: str) -> str | None: ...

    def record_sync(self, source: str, at: datetime) -> None:
        """Called once when a scheduled sync() run ends without error. `at` is when that run was due to
        start. Never the time of a batch, an event or the end of the run: those reveal hidden activity."""
        ...

    def reply_threads(self, container_id: str) -> set[str]:
        """For syncing only. The thread ids in a container with at least one stored item besides the root."""
        ...

    def incarnation(self, container_id: str) -> int | None:
        """For syncing only. Rises each time a deleted container is stored again. None if not stored now."""
        ...

    def resolve_scope(self, caller: Caller) -> Scope: ...
    def recheck(self, scope: Scope, item_ids: Sequence[str]) -> set[str]:
        """The subset still readable under the current ACL state. Can only remove."""
        ...

    def items(self, scope: Scope, ids: Sequence[str]) -> dict[str, Item]:
        """Unknown and forbidden ids are both simply absent."""
        ...

    def chunks(self, scope: Scope, ids: Sequence[int]) -> dict[int, Chunk]: ...
    def thread(self, scope: Scope, thread_id: str) -> list[Item]: ...
    def links(self, scope: Scope, item_id: str) -> list[Link]:
        """Links in both directions, source and text."""
        ...

    def links_among(self, scope: Scope, item_ids: Sequence[str], rels: Collection[str]) -> list[Link]:
        """links() for many items at once, only these relations, with the same checks on both ends."""
        ...

    def with_replies(self, scope: Scope, item_ids: Sequence[str]) -> set[str]:
        """The given ids that are the root of a thread with at least one other readable item."""
        ...

    def find(self, scope: Scope, keys: Sequence[str]) -> dict[str, list[str]]:
        """Readable item ids per key or URL, ignoring case. Unknown and forbidden keys are both absent."""
        ...

    def names(self, scope: Scope, principal_ids: Sequence[str]) -> dict[str, str]:
        """Display names, only for principals that appear on an item readable in this scope."""
        ...

    def container_names(self, scope: Scope) -> dict[str, str]: ...

    def person_for_email(self, email: str) -> str | None: ...
    def person_to_sign_in(self, email: str) -> str | None: ...
    def person_of(self, principal_id: str) -> str | None: ...
    def changes(self, scope: Scope, item_id: str) -> list[Change]: ...
    def freshness(self, scope: Scope) -> dict[str, datetime]:
        """The last time given to record_sync, per source where the caller can read a container."""
        ...

    def read(self) -> sqlite3.Connection:
        """A read-only connection holding one snapshot, for index searches."""
        ...

    def snapshot(self) -> AbstractContextManager[sqlite3.Connection]:
        """The same, for as long as the block runs. The connection may be used again afterwards."""
        ...


class PeopleAdmin(Protocol):
    """For the local administrator's command line only. The server must never be given this."""

    def add_person(self, name: str, email: str) -> str: ...
    def link_person(self, person_id: str, principal_id: str) -> None: ...
    def unlink_person(self, person_id: str, principal_id: str) -> None: ...
    def people(self) -> list[Person]: ...

    def access_health(self) -> dict[str, AccessHealth]:
        """Per source, how much is hidden for want of a good reader list."""
        ...

    def forget_source(self, source: str) -> None:
        """Delete everything stored about a source, then shrink the files so its text is gone from disk.
        A later reconnect starts from nothing."""
        ...


class Searcher(Protocol):
    def search(self, scope: Scope, request: SearchRequest) -> SearchPage: ...


class Embedder(Protocol):
    name: str
    dim: int

    def documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    def query(self, text: str) -> list[float]: ...


class Reranker(Protocol):
    name: str

    def scores(self, query: str, texts: Sequence[str]) -> list[float]: ...


class Unfinished(RuntimeError):
    """Raised by a connector at the end of a run that did everything except the parts it names. The message is
    shown to the operator: source ids, counts and error codes only, never names, text, URLs or tokens."""


class Connector(Protocol):
    """One instance per source and process. sync, access and Slack's listen run at the same time in separate
    threads, at most one call of each kind (access with and without sweep count as two). Guard shared state
    with a lock, copy it before iterating, and never hold the lock while waiting or making a request."""
    source: str

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        """Backfill when cursor is None, otherwise changes since it. Each batch is safe to apply twice.
        Containers and their ACLs come before, or with, the first item in them.

        The caller applies each batch before asking for the next. The cursor records, per container, the
        incarnation its content was fetched under, read after the container's batch was applied. If the
        store now reports another one, the content was deleted meanwhile: backfill that container again.

        reply_threads is Store.reply_threads, for sources that do not say when a thread loses its last reply.
        """
        ...

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        """Full reconciliation of containers, ACLs and groups, without content. These come first.
        Every principal is sent again each time: an account not seen for 24 hours counts as inactive, also
        where an ACL names it directly or through a group.
        With sweep, complete item listings follow, so that lost deletions are repaired."""
        ...
