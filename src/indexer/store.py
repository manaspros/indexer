"""One SQLite file holding content, access rules and history, changed together in one transaction.

How access is decided is in resolve_scope(). Everything unknown, unreadable or too old means no access.
Every read filters by the scope it is given; recheck() works the scope out again from current state.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import shutil
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from heapq import heappop, heappush
from pathlib import Path
from typing import Any

from . import identity
from .chunking import chunk_item
from .models import (
    AccessHealth,
    AdminRules,
    Caller,
    Change,
    Chunk,
    Container,
    Item,
    Link,
    Person,
    Principal,
    Scan,
    Scope,
    SyncBatch,
)
from .ports import ChunkIndex, RefExtractor
from .sql import rows_at_once

log = logging.getLogger(__name__)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_BUSY_TIMEOUT = 30
_MAPPED_BYTES = 2**31 - 2**16  # the most SQLite allows; searches over a big index read less from disk
_SCAN_MEMORY = 24 * 3600.0
_RENAME_STEP = 500
# Seconds after a write until the write-ahead log is emptied. Deleted text is readable in it until then.
LOG_LIFETIME = 30.0

# after, before, thread_id, include_replies, id_prefix of a Scan
_Window = tuple[float, float, str | None, bool, str]

# Times are UTC epoch seconds. `observed_at` is when the source was read; older data never overrides newer.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS containers(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT, name TEXT, url TEXT,
    acl_mode TEXT NOT NULL, acl_complete INTEGER NOT NULL, observed_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS containers_source ON containers(source, acl_mode);
-- How often a container was stored after being absent. Outlives the container.
CREATE TABLE IF NOT EXISTS incarnations(container_id TEXT PRIMARY KEY, number INTEGER NOT NULL) WITHOUT ROWID;
-- Lineage, so that an exclusion also covers what comes from an excluded container. Ids only. Both outlive
-- the container, and former ids also outlive the source: it mentions each of them only once.
CREATE TABLE IF NOT EXISTS container_parents(
    container_id TEXT, parent_id TEXT, PRIMARY KEY(container_id, parent_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS former_ids(
    container_id TEXT, former_id TEXT, PRIMARY KEY(container_id, former_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS acl_principals(
    principal_id TEXT, container_id TEXT, PRIMARY KEY(principal_id, container_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS acl_principals_container ON acl_principals(container_id);

CREATE TABLE IF NOT EXISTS principals(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL, name TEXT, email TEXT,
    email_verified INTEGER, is_member INTEGER, active INTEGER, observed_at REAL NOT NULL);
-- readable = 0: the member list could not be read.
CREATE TABLE IF NOT EXISTS member_lists(
    group_id TEXT PRIMARY KEY, readable INTEGER NOT NULL, observed_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS group_members(
    group_id TEXT, member_id TEXT, PRIMARY KEY(group_id, member_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS group_members_member ON group_members(member_id);
-- Direct and nested membership. observed_at is the oldest list on the freshest path between the two.
CREATE TABLE IF NOT EXISTS principal_closure(
    member_id TEXT, group_id TEXT, observed_at REAL NOT NULL, PRIMARY KEY(member_id, group_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS principal_closure_group ON principal_closure(group_id);

CREATE TABLE IF NOT EXISTS items(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, container_id TEXT NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    author_id TEXT, url TEXT, thread_id TEXT, status TEXT, properties TEXT NOT NULL,
    url_key TEXT, key TEXT, observed_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS items_container_created ON items(container_id, created_at);
CREATE INDEX IF NOT EXISTS items_container_id ON items(container_id, id);
CREATE INDEX IF NOT EXISTS items_container_thread ON items(container_id, thread_id, id);
DROP INDEX IF EXISTS items_container;
CREATE INDEX IF NOT EXISTS items_thread_container ON items(thread_id, container_id, id);
DROP INDEX IF EXISTS items_thread;
-- Author, assignee, lead and code owners.
CREATE TABLE IF NOT EXISTS item_principals(
    principal_id TEXT, item_id TEXT, PRIMARY KEY(principal_id, item_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS item_principals_item ON item_principals(item_id);
CREATE INDEX IF NOT EXISTS items_url_key ON items(url_key);
CREATE INDEX IF NOT EXISTS items_key ON items(key);
CREATE TABLE IF NOT EXISTS chunks(
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, container_id TEXT NOT NULL,
    ord INTEGER NOT NULL, start INTEGER NOT NULL, prefix TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_item ON chunks(item_id);
CREATE INDEX IF NOT EXISTS chunks_container ON chunks(container_id);
-- What was deleted and when, so that older data cannot bring it back. Ids only.
-- moved_to: the item was not deleted but seen in this container, which we did not know.
CREATE TABLE IF NOT EXISTS tombstones(
    id TEXT PRIMARY KEY, observed_at REAL NOT NULL, moved_to TEXT) WITHOUT ROWID;

-- Renamed containers whose chunks still quote the old name, done up to and including after_id.
CREATE TABLE IF NOT EXISTS unfinished_renames(
    container_id TEXT PRIMARY KEY, after_id TEXT NOT NULL) WITHOUT ROWID;
-- Recent complete listings, and the ids they had that were not stored yet. An item read before such a
-- listing but applied after it was deleted in between, unless the listing had it.
CREATE TABLE IF NOT EXISTS scans(
    id INTEGER PRIMARY KEY, container_id TEXT NOT NULL, observed_at REAL NOT NULL, after REAL NOT NULL,
    before REAL NOT NULL, thread_id TEXT, include_replies INTEGER NOT NULL, id_prefix TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS scans_thread ON scans(container_id, thread_id, observed_at);
CREATE INDEX IF NOT EXISTS scans_observed ON scans(observed_at);
DROP INDEX IF EXISTS scans_container;
CREATE TABLE IF NOT EXISTS scan_awaited(
    scan_id INTEGER, item_id TEXT, PRIMARY KEY(scan_id, item_id)) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS links(
    id INTEGER PRIMARY KEY, src TEXT, rel TEXT, dst TEXT, basis TEXT, evidence TEXT, origin TEXT,
    UNIQUE(src, rel, dst, basis, evidence, origin));
CREATE INDEX IF NOT EXISTS links_dst ON links(dst);
CREATE TABLE IF NOT EXISTS link_evidence(
    item_id TEXT, link_id INTEGER, PRIMARY KEY(item_id, link_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS link_evidence_link ON link_evidence(link_id);
CREATE TABLE IF NOT EXISTS refs(
    item_id TEXT, rel TEXT, key TEXT, basis TEXT, PRIMARY KEY(item_id, rel, key)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS refs_key ON refs(key);
CREATE TABLE IF NOT EXISTS changes(item_id TEXT, field TEXT, old TEXT, new TEXT, at REAL, actor_id TEXT);
-- NULLs never count as equal in a unique index; an empty blob stands in for them.
CREATE UNIQUE INDEX IF NOT EXISTS changes_once ON changes(
    item_id, at, field, ifnull(old, x''), ifnull(new, x''), ifnull(actor_id, x''));
CREATE INDEX IF NOT EXISTS changes_actor ON changes(actor_id);

CREATE TABLE IF NOT EXISTS sync_state(source TEXT PRIMARY KEY, cursor TEXT, synced_at REAL);
CREATE TABLE IF NOT EXISTS acl_version(version INTEGER NOT NULL);
INSERT INTO acl_version SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM acl_version)
"""

_ITEM = (
    "id, source, container_id, kind, title, body, created_at, updated_at, author_id, url, thread_id,"
    " status, properties"
)
_CHUNK = "id, item_id, container_id, ord, start, prefix, text"
_LINK = "src, rel, dst, basis, evidence, origin"
_IN = "IN (SELECT value FROM json_each(?))"

_READABLE = f"""
WITH mine(id, observed_at) AS (
    SELECT value, 1e18 FROM json_each(:accounts)
    UNION ALL
    SELECT group_id, max(observed_at) FROM principal_closure
    WHERE member_id IN (SELECT value FROM json_each(:accounts)) GROUP BY group_id
),
usable AS (
    SELECT id, source, acl_mode, CASE acl_mode WHEN 'members' THEN :oldest_members ELSE :oldest_restricted END
        AS oldest
    FROM containers WHERE acl_complete AND acl_mode IN ('members', 'restricted')
        AND observed_at >= CASE acl_mode WHEN 'members' THEN :oldest_members ELSE :oldest_restricted END
        AND (:among IS NULL OR id {_IN.replace("?", ":among")})
)
SELECT id, source, acl_mode FROM usable
WHERE acl_mode = 'members' AND source {_IN.replace("?", ":member_of")}
UNION ALL
SELECT c.id, c.source, c.acl_mode FROM mine
CROSS JOIN acl_principals a ON a.principal_id = mine.id
CROSS JOIN usable c ON c.id = a.container_id
WHERE mine.observed_at >= c.oldest AND (:among IS NULL OR a.container_id {_IN.replace("?", ":among")})
"""


def pause() -> None:
    """Between two steps of long work: SQLite gives a waiting writer no turn unless we leave a gap."""
    time.sleep(0.05)


class SqliteStore:
    """Implements ports.Store and ports.PeopleAdmin. Safe to share between threads; close it when done.

    `rejected` holds the ids from the last batch whose container is unknown. They were not stored.
    A scope goes stale with time as well as with acl_version, so don't cache one for long.
    """

    def __init__(
        self,
        path: str | Path,
        indexes: Sequence[ChunkIndex] = (),
        admin: AdminRules = AdminRules(),
        extract_refs: RefExtractor | None = None,
        *,
        max_age_restricted: timedelta = timedelta(hours=1),
        max_age_members: timedelta = timedelta(hours=24),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._path = Path(path).resolve()
        self._indexes = list(indexes)
        self._admin = admin
        self._extract_refs = extract_refs
        self._max_age = {"restricted": max_age_restricted, "members": max_age_members}
        self._clock = clock
        self._lock = threading.Lock()
        self._log_timer: threading.Timer | None = None
        self._closed = False
        self._idle_readers: list[sqlite3.Connection] = []
        self._idle_searcher: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(1)
        self.rejected: tuple[str, ...] = ()
        self._db = sqlite3.connect(
            self._path, isolation_level=None, check_same_thread=False, timeout=_BUSY_TIMEOUT
        )
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = NORMAL")
        self._db.execute("PRAGMA cache_size = -65536")  # 64 MB: updating the search index rereads many pages
        self._db.execute("PRAGMA secure_delete = ON")  # overwrite deleted text in the file
        with self._transaction() as db:
            for statement in _SCHEMA.split(";\n"):
                db.execute(statement)
            identity.create(db)
            for index in self._indexes:
                index.create(db)
        with self._lock:
            self._empty_log_later()  # a crash may have left deleted text in it
        self._finish_renames()

    def close(self) -> None:
        self._close_idle()
        with self._lock:
            if self._log_timer:
                self._log_timer.cancel()
                self._empty_log()
            self._closed = True
            self._db.close()

    def __enter__(self) -> SqliteStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # --- writing ------------------------------------------------------------------------------------

    def apply(self, batch: SyncBatch) -> None:
        with self._transaction() as db:
            rejected = _Apply(db, batch, self._indexes, self._extract_refs, self._clock()).run()
        self.rejected = tuple(rejected)
        if rejected:
            log.warning(
                "%s: %d items not stored, container unknown: %s",
                batch.source,
                len(rejected),
                ", ".join(rejected[:20]),
            )

        self._finish_renames()

    def maintain(self, step: Callable[[sqlite3.Connection], None]) -> None:
        """Run one short step of an index's own upkeep, in a transaction of its own."""
        with self._transaction() as db:
            step(db)

    def _finish_renames(self) -> None:
        """In small transactions, so others can write in between. After a crash, opening the store resumes."""
        with self._snapshot() as db:
            unfinished = db.execute("SELECT 1 FROM unfinished_renames").fetchone()
        while unfinished:
            with self._transaction() as db:
                unfinished = _finish_rename_step(db, self._indexes)
            if unfinished:
                pause()

    def access_health(self) -> dict[str, AccessHealth]:
        """Per source, how many containers nobody can read for now. For the operator, never for a caller."""
        oldest = self._oldest_allowed()
        with self._snapshot() as db:
            rows = db.execute(
                "SELECT source, count(*), sum(NOT acl_complete), sum(acl_complete AND observed_at <"
                " CASE acl_mode WHEN 'members' THEN ? ELSE ? END) FROM containers GROUP BY source",
                (oldest["members"], oldest["restricted"]),
            )
            return {source: AccessHealth(*counts) for source, *counts in rows}

    def record_sync(self, source: str, at: datetime) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO sync_state(source, synced_at) VALUES (?, ?)"
                " ON CONFLICT(source) DO UPDATE SET synced_at = excluded.synced_at",
                (source, _epoch(at)),
            )

    def forget_source(self, source: str) -> None:
        """Stop syncing the source first: a batch that arrives later is stored again."""
        if source == identity.LOCAL_SOURCE:
            raise ValueError("people added by the administrator are not a source")
        with self._transaction() as db:
            _forget(db, source, self._indexes)
            _bump_acl_version(db)
        self._shrink()

    def _shrink(self) -> None:
        """Rewrite the file without its free pages, and empty the write-ahead log."""
        with self._lock:
            # VACUUM writes a full copy, then writes it again through the log.
            needed = 2 * self._path.stat().st_size
            if disk_free(self._path) < needed:
                raise OSError(
                    f"The data was deleted, but shrinking the file needs {needed:,} bytes"
                    " of free disk space. Free some and forget the source again."
                )
            # Windows cannot shrink a file that a connection has mapped. If another process has, the file
            # stays long, so overwrite the deleted text first: a checkpoint skips pages past the new end.
            self._close_idle()
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._db.execute("VACUUM")
            [(blocked, _, _)] = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if blocked:
            raise OSError(
                "The data was deleted, but a running search kept the log file in use."
                " Forget the source again."
            )

    def add_person(self, name: str, email: str) -> str:
        with self._transaction() as db:
            _bump_acl_version(db)
            return identity.add_person(db, name, email)

    def link_person(self, person_id: str, principal_id: str) -> None:
        with self._transaction() as db:
            if identity.link(db, person_id, principal_id):
                _bump_acl_version(db)

    def unlink_person(self, person_id: str, principal_id: str) -> None:
        with self._transaction() as db:
            if identity.unlink(db, person_id, principal_id):
                _bump_acl_version(db)

    def people(self) -> list[Person]:
        with self._snapshot() as db:
            return identity.people(db)

    # --- access -------------------------------------------------------------------------------------

    def person_for_email(self, email: str) -> str | None:
        """The person whose active account holds this verified email, if there is exactly one."""
        with self._snapshot() as db:
            return identity.person_for_email(db, email)

    def person_to_sign_in(self, email: str) -> str | None:
        """The person a sign-in by this email is, or None. Stricter than person_for_email: see identity."""
        with self._snapshot() as db:
            return identity.person_to_sign_in(db, email, self._oldest_allowed()["members"])

    def person_of(self, principal_id: str) -> str | None:
        with self._snapshot() as db:
            return identity.person_of(db, principal_id)

    def resolve_scope(self, caller: Caller) -> Scope:
        with self._snapshot() as db:
            return self._resolve(db, caller)

    def recheck(self, scope: Scope, item_ids: Sequence[str]) -> set[str]:
        with self._snapshot() as db:
            holding = _column(db, f"SELECT container_id FROM items WHERE id {_IN}", _json(item_ids))
            allowed = self._resolve(db, scope.caller, holding & scope.containers).containers
            return _readable_items(db, allowed, item_ids)

    def _resolve(self, db: sqlite3.Connection, caller: Caller, among: set[str] | None = None) -> Scope:
        """From current state. With `among`, leaves out every other container."""
        [(version,)] = db.execute("SELECT version FROM acl_version")
        oldest = self._oldest_allowed()
        # An old record cannot show that an account is still active, so it counts for nothing, even where a
        # recent reader list names it. No source lists the accounts the administrator added.
        accounts = db.execute(
            "SELECT id, source, is_member FROM principals WHERE kind = 'user' AND active"
            f" AND (observed_at >= ? OR source = ?) AND id {_IN}",
            (
                oldest["members"],
                identity.LOCAL_SOURCE,
                _json(identity.principals_of(db, caller.person_id)),
            ),
        ).fetchall()
        readable = rows_at_once(
            db,
            "id, source, acl_mode",
            f"FROM ({_READABLE})",
            {
                "accounts": _json(id for id, _, _ in accounts),
                "member_of": _json({source for _, source, is_member in accounts if is_member}),
                "oldest_members": oldest["members"],
                "oldest_restricted": oldest["restricted"],
                "among": None if among is None else _json(among),
            },
        )
        permitted = {id for id, source, mode in readable if self._permitted(caller, id, source, mode)}
        return Scope(caller, frozenset(permitted - _excluded(db, self._admin, permitted)), version)

    def _oldest_allowed(self) -> dict[str, float]:
        now = self._clock()
        return {mode: _epoch(now - age) for mode, age in self._max_age.items()}

    def _permitted(self, caller: Caller, container_id: str, source: str, mode: str) -> bool:
        grant, admin = caller.grant, self._admin
        return (
            (mode == "members" or grant.private or container_id in grant.containers)
            and (grant.sources is None or source in grant.sources)
            and (caller.session_sources is None or source in caller.session_sources)
            and source not in admin.excluded_sources
        )

    # --- reading ------------------------------------------------------------------------------------

    def items(self, scope: Scope, ids: Sequence[str]) -> dict[str, Item]:
        with self._view(scope) as (db, containers):
            return _load_items(db, _readable_items(db, containers, ids))

    def chunks(self, scope: Scope, ids: Sequence[int]) -> dict[int, Chunk]:
        with self._view(scope) as (db, containers):
            rows = db.execute(f"SELECT {_CHUNK} FROM chunks WHERE id {_IN}", (_json(ids),))
            chunks = [Chunk(*row) for row in rows]
            readable = containers.intersection(chunk.container_id for chunk in chunks)
            return {chunk.id: chunk for chunk in chunks if chunk.container_id in readable}

    def thread(self, scope: Scope, thread_id: str) -> list[Item]:
        with self._view(scope) as (db, containers):
            rows = db.execute(
                "SELECT DISTINCT container_id FROM items WHERE thread_id = ?1 UNION"
                " SELECT container_id FROM items WHERE id = ?1",
                (thread_id,),
            ).fetchall()
            readable = _json(containers.intersection(id for (id,) in rows))
            rows = db.execute(
                f"SELECT {_ITEM} FROM items WHERE id IN"
                " (SELECT id FROM items WHERE (thread_id = ?1 OR id = ?1)"
                " AND container_id IN (SELECT value FROM json_each(?2))) ORDER BY created_at, id",
                (thread_id, readable),
            )
            return [_item(row) for row in rows]

    def changes(self, scope: Scope, item_id: str) -> list[Change]:
        with self._view(scope) as (db, containers):
            if not _readable_items(db, containers, [item_id]):
                return []
            rows = db.execute(
                "SELECT item_id, field, old, new, at, actor_id FROM changes WHERE item_id = ?"
                " ORDER BY at, rowid",
                (item_id,),
            )
            return [Change(id, field, old, new, _time(at), actor) for id, field, old, new, at, actor in rows]

    def links(self, scope: Scope, item_id: str) -> list[Link]:
        with self._view(scope) as (db, containers):
            return _links(db, containers, [item_id])

    def links_among(self, scope: Scope, item_ids: Sequence[str], rels: Collection[str]) -> list[Link]:
        with self._view(scope) as (db, containers):
            return _links(db, containers, item_ids, rels)

    def with_replies(self, scope: Scope, item_ids: Sequence[str]) -> set[str]:
        with self._view(scope) as (db, containers):
            rows = db.execute(
                "SELECT DISTINCT thread_id, container_id FROM items"
                f" WHERE thread_id {_IN} AND id != thread_id",
                (_json(item_ids),),
            ).fetchall()
            readable = containers.intersection(container_id for _, container_id in rows)
            answered = {root for root, container_id in rows if container_id in readable}
            return _readable_items(db, containers, answered)

    def find(self, scope: Scope, keys: Sequence[str]) -> dict[str, list[str]]:
        with self._view(scope) as (db, containers):
            found = {key: sorted(_items_with_key(db, containers, _key(key))) for key in keys}
            return {key: ids for key, ids in found.items() if ids}

    def names(self, scope: Scope, principal_ids: Sequence[str]) -> dict[str, str]:
        with self._view(scope) as (db, containers):
            shown = _appearing(db, containers, set(principal_ids))
            return dict(db.execute(f"SELECT id, name FROM principals WHERE id {_IN}", (_json(shown),)))

    def container_names(self, scope: Scope) -> dict[str, str]:
        with self._view(scope) as (db, containers):
            return {id: containers.names[id] for id in containers.intersection(scope.containers)}

    def cursor(self, source: str) -> str | None:
        with self._snapshot() as db:
            row = db.execute("SELECT cursor FROM sync_state WHERE source = ?", (source,)).fetchone()
            return row[0] if row else None

    def reply_threads(self, container_id: str) -> set[str]:
        with self._snapshot() as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT thread_id FROM items WHERE container_id = ? AND thread_id IS NOT NULL"
                    " AND thread_id != id",
                    (container_id,),
                )
            }

    def incarnation(self, container_id: str) -> int | None:
        with self._snapshot() as db:
            row = db.execute(
                "SELECT number FROM incarnations JOIN containers ON id = container_id WHERE container_id = ?",
                (container_id,),
            ).fetchone()
            return row[0] if row else None

    def freshness(self, scope: Scope) -> dict[str, datetime]:
        with self._view(scope) as (db, containers):
            sources = {containers.sources[id] for id in containers.intersection(scope.containers)}
            rows = db.execute(
                f"SELECT source, synced_at FROM sync_state WHERE synced_at IS NOT NULL AND source {_IN}",
                (_json(sources),),
            )
            return {source: _time(at) for source, at in rows}

    def read(self) -> sqlite3.Connection:
        """A read-only connection holding one snapshot, for index searches. The caller closes it."""
        db = self._open_reader()
        _start_snapshot(db)
        return db

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """Like read(), but one connection is kept for the next search: a new one maps the file again, which
        costs more than much of a search. Never more than one, because each keeps the pages it has touched
        mapped, and several doing so made searches at the same time several times slower."""
        try:
            db = self._idle_searcher.get_nowait()
        except queue.Empty:
            db = self._open_reader()
        try:
            _start_snapshot(db)
            yield db
            db.execute("COMMIT")
        except BaseException:
            db.close()
            raise
        if self._closed:
            db.close()
            return
        try:
            self._idle_searcher.put_nowait(db)
        except queue.Full:
            db.close()

    def _close_idle(self) -> None:
        while self._idle_readers:
            self._idle_readers.pop().close()
        with suppress(queue.Empty):
            self._idle_searcher.get_nowait().close()

    def _open_reader(self) -> sqlite3.Connection:
        uri = self._path.as_uri() + "?mode=ro"
        db = sqlite3.connect(
            uri, uri=True, isolation_level=None, check_same_thread=False, timeout=_BUSY_TIMEOUT
        )
        db.execute(f"PRAGMA mmap_size = {_MAPPED_BYTES}")
        return db

    @contextmanager
    def _view(self, scope: Scope) -> Iterator[tuple[sqlite3.Connection, _Containers]]:
        with self._snapshot() as db:
            yield db, _Containers(db, scope, self._oldest_allowed())

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        """Reuses connections: opening one takes longer than most reads."""
        try:
            db = self._idle_readers.pop()
        except IndexError:
            db = self._open_reader()
        try:
            _start_snapshot(db)
            yield db
            db.execute("COMMIT")
        except BaseException:
            db.close()
            raise
        self._idle_readers.append(db)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            before = self._db.total_changes
            try:
                yield self._db
                self._db.execute("COMMIT")
                if self._db.total_changes != before:
                    self._empty_log_later()
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def _empty_log_later(self) -> None:
        """Not at once: many writes share one checkpoint. The caller holds the lock."""
        if self._log_timer is None:
            self._log_timer = threading.Timer(LOG_LIFETIME, self._on_log_timer)
            self._log_timer.daemon = True
            self._log_timer.start()

    def _on_log_timer(self) -> None:
        with self._lock:
            self._log_timer = None
            if not self._closed and not self._empty_log():
                self._empty_log_later()

    def _empty_log(self) -> bool:
        """False if a search or another process is using the log. Never waits for them."""
        self._db.execute("PRAGMA busy_timeout = 0")
        try:
            [(blocked, _, _)] = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return not blocked
        except sqlite3.OperationalError as error:
            log.warning("could not empty the log file: %s", error)
            return False
        finally:
            self._db.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT * 1000}")


class _Containers:
    """The containers of a scope whose access data is, right now, still complete and recent enough."""

    def __init__(self, db: sqlite3.Connection, scope: Scope, oldest_allowed: dict[str, float]) -> None:
        self._db = db
        self._scope = scope.containers
        self._oldest_allowed = oldest_allowed
        self._checked: set[str] = set()
        # Of every container that intersection() found readable.
        self.names: dict[str, str] = {}
        self.sources: dict[str, str] = {}

    def intersection(self, ids: Iterable[str]) -> set[str]:
        """Those that may be read. One statement however many there are: a scope can hold thousands."""
        asked = self._scope.intersection(ids)
        if unknown := asked - self._checked:
            usable = rows_at_once(
                self._db,
                "id, name, source",
                f"FROM containers WHERE id {_IN} AND acl_complete"
                " AND observed_at >= CASE acl_mode WHEN 'members' THEN ? WHEN 'restricted' THEN ? END",
                (_json(unknown), self._oldest_allowed["members"], self._oldest_allowed["restricted"]),
            )
            self._checked |= unknown
            self.names |= {id: name for id, name, _ in usable}
            self.sources |= {id: source for id, _, source in usable}
        return asked & self.names.keys()


class _Apply:
    """One batch inside one transaction: deletions, lost access, new access, then content."""

    def __init__(
        self,
        db: sqlite3.Connection,
        batch: SyncBatch,
        indexes: list[ChunkIndex],
        extract_refs: RefExtractor | None,
        now: datetime,
    ) -> None:
        self.db = db
        self.batch = _clean_batch(batch)
        self.indexes = indexes
        self.extract_refs = extract_refs
        self.now = _epoch(now)
        # A clock that runs ahead must not keep access alive for longer.
        self.observed_at = min(_epoch(batch.observed_at), self.now)
        self.access_changed = False
        self.stale_threads: set[str] = set()  # first messages that changed, moved or went away

    def run(self) -> list[str]:
        self._remember_former_ids()
        self._delete()
        containers, principals, members = self._newer_access()
        self._remove_access(containers, members)
        self._grant_access(containers, principals, members)
        rejected = self._store_items()
        self._store_changes()
        self._finish()
        return rejected

    def _remember_former_ids(self) -> None:
        """From every container, also one whose access data is too old to use."""
        for container in self.batch.containers:
            if container.formerly:
                self._access(
                    "INSERT OR IGNORE INTO former_ids VALUES (?, ?)", container.id, container.formerly
                )

    # --- deletions ----------------------------------------------------------------------------------

    def _delete(self) -> None:
        containers = set(self.batch.deleted_containers)
        if self.batch.all_containers is not None:
            containers |= _column(
                self.db,
                f"SELECT id FROM containers WHERE source = ? AND observed_at <= ? AND id NOT {_IN}",
                self.batch.source,
                self.observed_at,
                _json(self.batch.all_containers),
            )
        gone = _json(containers)
        self._delete_items(
            [
                *self.batch.deleted_items,
                *_column(self.db, f"SELECT id FROM items WHERE container_id {_IN}", gone),
                *(id for scan in self.batch.scans for id in self._missing_from(scan)),
            ]
        )
        self._bury(containers)
        self._forget_scans(f"container_id {_IN}", gone)
        self._remember_scans()
        self.db.execute(f"DELETE FROM acl_principals WHERE container_id {_IN}", (gone,))
        if self.db.execute(f"DELETE FROM containers WHERE id {_IN}", (gone,)).rowcount:
            self.access_changed = True

    def _missing_from(self, scan: Scan) -> set[str]:
        sql = "SELECT id, thread_id, created_at FROM items WHERE container_id = ? AND observed_at <= ?"
        values: list[Any] = [scan.container_id, self.observed_at]
        # Only narrows what is read, by an index: _covers() decides.
        if scan.thread_id is not None:
            sql += " AND id IN (SELECT id FROM items WHERE thread_id = ? UNION SELECT ?)"
            values += [scan.thread_id, scan.thread_id]
        elif scan.id_prefix:
            sql += " AND id >= ? AND id <= ?"
            values += [scan.id_prefix, scan.id_prefix + "\U0010ffff"]
        else:
            sql += " AND created_at >= ? AND created_at < ?"
            values += _window(scan)[:2]
        rows = self.db.execute(sql, values)
        window = _window(scan)
        return {
            id
            for id, thread_id, created_at in rows
            if id not in scan.ids and _covers(window, id, thread_id, created_at)
        }

    def _remember_scans(self) -> None:
        """Runs before the batch's own items are stored. Keeps listings for a day: batches lag far less."""
        if self.batch.scans:
            self._forget_scans("observed_at < ?", self.now - _SCAN_MEMORY)
        for scan in self.batch.scans:
            window = _window(scan)
            values = (scan.container_id, self.observed_at, *window)
            same = " AND ".join(
                f"{column} IS ?"
                for column in ("container_id", "after", "before", "thread_id", "include_replies", "id_prefix")
            )
            self._forget_scans(f"{same} AND observed_at <= ?", scan.container_id, *window, self.observed_at)
            added = self.db.execute(
                "INSERT INTO scans(container_id, observed_at, after, before, thread_id, include_replies,"
                " id_prefix) VALUES (?, ?, ?, ?, ?, ?, ?)",
                values,
            )
            stored = _column(self.db, f"SELECT id FROM items WHERE id {_IN}", _json(scan.ids))
            self.db.executemany(
                "INSERT INTO scan_awaited VALUES (?, ?)", [(added.lastrowid, id) for id in scan.ids - stored]
            )

    def _forget_scans(self, condition: str, *values: Any) -> None:
        old = _json(_column(self.db, f"SELECT id FROM scans WHERE {condition}", *values))
        self.db.execute(f"DELETE FROM scan_awaited WHERE scan_id {_IN}", (old,))
        self.db.execute(f"DELETE FROM scans WHERE id {_IN}", (old,))

    def _deleted_before_applied(self, items: Iterable[Item]) -> set[str]:
        by_container = defaultdict(list)
        threads = set()
        for item in items:
            by_container[item.container_id].append(item)
            threads |= {item.id, item.thread_id}
        gone: set[str] = set()
        for scan_id, container_id, *window in self.db.execute(
            "SELECT id, container_id, after, before, thread_id, include_replies, id_prefix FROM scans"
            f" WHERE container_id {_IN} AND observed_at > ? AND (thread_id IS NULL OR thread_id {_IN})",
            (_json(by_container), self.observed_at, _json(threads)),
        ).fetchall():
            covered = {
                item.id
                for item in by_container[container_id]
                if _covers(tuple(window), item.id, item.thread_id, _epoch(item.created_at))
            }
            gone |= covered - _column(
                self.db,
                f"SELECT item_id FROM scan_awaited WHERE scan_id = ? AND item_id {_IN}",
                scan_id,
                _json(covered),
            )
        return gone

    def _delete_items(self, ids: Iterable[str]) -> None:
        """Always obeyed, even if an item was read after its deletion event: reads can lag behind.

        Links that other items give evidence for stay. Nobody sees them unless the item comes back.
        """
        ids = set(ids)
        if not ids:
            return
        _drop_chunks(self.db, self.indexes, _chunks_of(self.db, ids))
        listed = _json(ids)
        self._drop_links(
            _column(
                self.db,
                f"SELECT link_id FROM link_evidence WHERE item_id {_IN}",
                listed,
            )
        )
        for table, column in (
            ("refs", "item_id"),
            ("item_principals", "item_id"),
            ("changes", "item_id"),
            ("items", "id"),
        ):
            self.db.execute(f"DELETE FROM {table} WHERE {column} {_IN}", (listed,))
        self._bury(ids)
        self.stale_threads |= ids

    def _bury(self, ids: Iterable[str], moved_to: str | None = None) -> None:
        self.db.executemany(
            "INSERT INTO tombstones VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE"
            " SET observed_at = max(observed_at, excluded.observed_at), moved_to = excluded.moved_to",
            [(id, self.observed_at, moved_to) for id in ids],
        )

    def _unbury(self, ids: Iterable[str]) -> None:
        self.db.execute(f"DELETE FROM tombstones WHERE id {_IN}", (_json(ids),))

    # --- access -------------------------------------------------------------------------------------

    def _newer_access(
        self,
    ) -> tuple[list[tuple[Container, float]], list[Principal], dict[str, list[str] | None]]:
        """The access data in the batch, without anything observed before what is stored."""
        batch, observed_at = self.batch, self.observed_at
        ids = [c.id for c in batch.containers]
        seen = self._observed("containers", "id", ids) | self._observed("tombstones", "id", ids)
        containers: dict[str, tuple[Container, float]] = {}
        for container in batch.containers:
            at = min(_epoch(container.acl.observed_at), observed_at)
            if at >= seen.get(container.id, at):
                containers[container.id] = (container, at)
                seen[container.id] = at
        seen = self._observed("principals", "id", [p.id for p in batch.principals])
        principals = {p.id: p for p in batch.principals if observed_at >= seen.get(p.id, observed_at)}
        seen = self._observed("member_lists", "group_id", batch.members)
        members = {g: m for g, m in batch.members.items() if observed_at >= seen.get(g, observed_at)}
        return list(containers.values()), list(principals.values()), members

    def _observed(self, table: str, column: str, ids: Iterable[str]) -> dict[str, float]:
        return dict(
            self.db.execute(f"SELECT {column}, observed_at FROM {table} WHERE {column} {_IN}", (_json(ids),))
        )

    def _remove_access(
        self, containers: list[tuple[Container, float]], members: dict[str, list[str] | None]
    ) -> None:
        for container, _ in containers:
            kept = _json(container.acl.principals)
            self._access(
                f"DELETE FROM acl_principals WHERE container_id = ? AND principal_id NOT {_IN}",
                container.id,
                kept,
            )
        for group, listed in members.items():
            self._access(
                f"DELETE FROM group_members WHERE group_id = ? AND member_id NOT {_IN}",
                group,
                _json(listed or ()),
            )

    def _grant_access(
        self,
        containers: list[tuple[Container, float]],
        principals: list[Principal],
        members: dict[str, list[str] | None],
    ) -> None:
        for container, at in containers:
            self._put_container(container, at)
        self._unbury(container.id for container, _ in containers)
        regroup = self._put_principals(principals)
        for group, listed in members.items():
            self.db.executemany(
                "INSERT OR IGNORE INTO group_members VALUES (?, ?)",
                [(group, member) for member in listed or ()],
            )
            self.db.execute(
                "INSERT OR REPLACE INTO member_lists VALUES (?, ?, ?)",
                (group, listed is not None, self.observed_at),
            )
        self._rebuild_closure(regroup | members.keys())

    def _put_container(self, c: Container, at: float) -> None:
        old = self.db.execute(
            "SELECT name, source, acl_mode, acl_complete FROM containers WHERE id = ?", (c.id,)
        ).fetchone()
        if old is None:
            self.db.execute(
                "INSERT INTO incarnations VALUES (?, 1) ON CONFLICT DO UPDATE SET number = number + 1",
                (c.id,),
            )
        if old and old[0] != c.name:
            self.db.execute("INSERT OR REPLACE INTO unfinished_renames VALUES (?, '')", (c.id,))
        if old is None or old[1:] != (c.source, c.acl.mode, c.acl.complete):
            self.access_changed = True
        self.db.execute(
            "INSERT OR REPLACE INTO containers VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (c.id, c.source, c.kind, c.name, c.url, c.acl.mode, c.acl.complete, at),
        )
        self._access(
            f"DELETE FROM container_parents WHERE container_id = ? AND parent_id NOT {_IN}",
            c.id,
            _json(c.parents),
        )
        for parent in c.parents:
            self._access("INSERT OR IGNORE INTO container_parents VALUES (?, ?)", c.id, parent)
        for principal in c.acl.principals:
            self._access("INSERT OR IGNORE INTO acl_principals VALUES (?, ?)", principal, c.id)

    def _put_principals(self, principals: list[Principal]) -> set[str]:
        """Store them and work out who is who again. Returns the groups that were switched on or off."""
        old = {
            row[0]: row
            for row in self.db.execute(
                "SELECT id, source, kind, name, email, email_verified, is_member, active FROM principals"
                f" WHERE id {_IN}",
                (_json(p.id for p in principals),),
            )
        }
        rows = [
            (p.id, p.source, p.kind, p.name, p.email, p.email_verified, p.is_member, p.active)
            for p in principals
        ]
        self.db.executemany(
            "INSERT OR REPLACE INTO principals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(*row, self.observed_at) for row in rows],
        )
        changed = [row for row in rows if row != old.get(row[0])]
        if any(row[0] not in old or row[6:] != old[row[0]][6:] for row in changed):
            self.access_changed = True
        if identity.refresh(self.db, [row[0] for row in changed]):
            self.access_changed = True
        return {row[0] for row in changed if row[2] == "group"}

    def _access(self, sql: str, *values: Any) -> None:
        if self.db.execute(sql, values).rowcount > 0:
            self.access_changed = True

    def _rebuild_closure(self, groups: set[str]) -> None:
        """Recompute these groups and every group that contains them."""
        if not groups:
            return
        affected = _column(
            self.db,
            "WITH RECURSIVE up(id) AS (SELECT value FROM json_each(?) UNION"
            " SELECT m.group_id FROM up JOIN group_members m ON m.member_id = up.id) SELECT id FROM up",
            _json(groups),
        )
        lists = dict(
            self.db.execute(
                "SELECT group_id, observed_at FROM member_lists WHERE readable AND group_id NOT IN"
                " (SELECT id FROM principals WHERE kind = 'group' AND NOT active)"
            )
        )
        children: dict[str, list[str]] = {}

        def members_of(group: str) -> list[str]:
            if group not in children:
                children[group] = [
                    m
                    for (m,) in self.db.execute(
                        "SELECT member_id FROM group_members WHERE group_id = ?", (group,)
                    )
                ]
            return children[group]

        before = {
            group: _column(self.db, "SELECT member_id FROM principal_closure WHERE group_id = ?", group)
            for group in affected
        }
        self.db.execute(f"DELETE FROM principal_closure WHERE group_id {_IN}", (_json(affected),))
        for group in affected:
            reached: dict[str, float] = {}
            # Freshest first, so the first visit to a member is along its freshest path.
            queue = [(-lists[group], group)] if group in lists else []
            done = set()
            while queue:
                age, current = heappop(queue)
                if current in done:
                    continue
                done.add(current)
                for member in members_of(current):
                    reached.setdefault(member, -age)
                    if member in lists and member not in done:
                        heappush(queue, (max(age, -lists[member]), member))
            self.db.executemany(
                "INSERT INTO principal_closure VALUES (?, ?, ?)",
                [(member, group, at) for member, at in reached.items()],
            )
            if reached.keys() != before[group]:
                self.access_changed = True

    # --- content ------------------------------------------------------------------------------------

    def _store_items(self) -> list[str]:
        incoming = {item.id: item for item in self.batch.items}
        seen = self._observed("items", "id", incoming) | self._observed("tombstones", "id", incoming)
        moved_to = dict(
            self.db.execute(f"SELECT id, moved_to FROM tombstones WHERE id {_IN}", (_json(incoming),))
        )
        outdated = {
            id
            for id, item in incoming.items()
            if self.observed_at < seen.get(id, self.observed_at) and moved_to.get(id) != item.container_id
        }
        unseen = [item for id, item in incoming.items() if id not in seen]
        outdated |= self._deleted_before_applied(unseen)
        fresh = {id: item for id, item in incoming.items() if id not in outdated}
        known = _column(
            self.db,
            f"SELECT id FROM containers WHERE id {_IN}",
            _json({item.container_id for item in fresh.values()}),
        )
        rejected = [id for id, item in fresh.items() if item.container_id not in known]
        self._delete_items(rejected)  # it is no longer where we last saw it
        for id in rejected:
            self._bury([id], moved_to=fresh.pop(id).container_id)

        old = _load_items(self.db, fresh)
        reindex, retext = set(), set()
        for id, item in fresh.items():
            before = old.get(id)
            if before is None or _indexed(before) != _indexed(item):
                reindex.add(id)
                self.stale_threads.add(id)
            if before is None or _referring(before) != _referring(item):
                retext.add(id)
        _drop_chunks(self.db, self.indexes, _chunks_of(self.db, reindex))
        self.db.executemany(
            f"INSERT OR REPLACE INTO items VALUES ({', '.join('?' * 16)})",
            [_item_row(item, self.observed_at) for item in fresh.values()],
        )
        self.db.execute(f"DELETE FROM item_principals WHERE item_id {_IN}", (_json(fresh),))
        self.db.executemany(
            "INSERT INTO item_principals VALUES (?, ?)",
            [(who, item.id) for item in fresh.values() for who in _people_on(item)],
        )
        self._unbury(fresh)
        quoting = _column(self.db, f"SELECT id FROM items WHERE thread_id {_IN}", _json(self.stale_threads))
        _write_chunks(self.db, self.indexes, reindex, quoting - reindex)
        self._store_refs([fresh[id] for id in retext])
        self._store_links(fresh, outdated | set(rejected))
        return sorted(rejected)

    def _store_refs(self, items: list[Item]) -> None:
        self.db.execute(f"DELETE FROM refs WHERE item_id {_IN}", (_json(item.id for item in items),))
        if self.extract_refs:
            rows = [
                (item.id, ref.rel, key, ref.basis)
                for item in items
                for ref in self.extract_refs(item)
                if (key := _key(ref.key))
            ]
            # Sorted, "recorded" comes before "stated" and wins when both name the same key.
            self.db.executemany("INSERT OR IGNORE INTO refs VALUES (?, ?, ?, ?)", sorted(rows))

    def _store_links(self, fresh: dict[str, Item], skipped: set[str]) -> None:
        """The batch's links replace every stored link that has one of its items as evidence."""
        new = {
            _link_row(link)
            for link in self.batch.links
            if link.evidence and not skipped.intersection(link.evidence)
        }
        stored = {
            tuple(row): id
            for id, *row in self.db.execute(
                f"SELECT id, {_LINK} FROM links WHERE id IN"
                f" (SELECT link_id FROM link_evidence WHERE item_id {_IN})",
                (_json(fresh),),
            )
        }
        self._drop_links(id for row, id in stored.items() if row not in new)
        for row in sorted(new - stored.keys()):
            added = self.db.execute(f"INSERT OR IGNORE INTO links({_LINK}) VALUES (?, ?, ?, ?, ?, ?)", row)
            if added.rowcount:
                self.db.executemany(
                    "INSERT INTO link_evidence VALUES (?, ?)",
                    [(item_id, added.lastrowid) for item_id in set(json.loads(row[4]))],
                )

    def _drop_links(self, ids: Iterable[int]) -> None:
        listed = _json(ids)
        self.db.execute(f"DELETE FROM links WHERE id {_IN}", (listed,))
        self.db.execute(f"DELETE FROM link_evidence WHERE link_id {_IN}", (listed,))

    def _store_changes(self) -> None:
        self.db.executemany(
            "INSERT OR IGNORE INTO changes SELECT ?1, ?2, ?3, ?4, ?5, ?6"
            " WHERE EXISTS (SELECT 1 FROM items WHERE id = ?1)",
            [(c.item_id, c.field, c.old, c.new, _epoch(c.at), c.actor_id) for c in self.batch.changes],
        )

    def _finish(self) -> None:
        self.db.execute(
            "INSERT INTO sync_state(source, cursor) VALUES (?, ?)"
            " ON CONFLICT(source) DO UPDATE SET cursor = ifnull(excluded.cursor, cursor)",
            (self.batch.source, self.batch.cursor),
        )
        if self.access_changed:
            _bump_acl_version(self.db)


# --- helpers ----------------------------------------------------------------------------------------


def disk_free(path: Path) -> int:
    return shutil.disk_usage(path.parent).free


def _forget(db: sqlite3.Connection, source: str, indexes: list[ChunkIndex]) -> None:
    """Delete by source, by container, and by the source prefix that every id carries."""
    prefix = source + ":"

    def named(column: str) -> str:
        return f"substr({column}, 1, {len(prefix)}) = ?"

    containers = _column(db, f"SELECT id FROM containers WHERE source = ? OR {named('id')}", source, prefix)
    items = _column(
        db,
        f"SELECT id FROM items WHERE source = ? OR {named('id')} OR container_id {_IN}",
        source,
        prefix,
        _json(containers),
    )
    if chunks := _chunks_of(db, items):
        for index in indexes:
            index.remove(db, chunks)
    links = _column(
        db,
        f"SELECT id FROM links WHERE {named('src')} OR {named('dst')} OR src {_IN} OR dst {_IN}"
        f" UNION SELECT link_id FROM link_evidence WHERE {named('item_id')} OR item_id {_IN}",
        prefix,
        prefix,
        _json(items),
        _json(items),
        prefix,
        _json(items),
    )
    principals = _column(db, f"SELECT id FROM principals WHERE source = ? OR {named('id')}", source, prefix)
    identity.forget(db, source, principals)
    scans = _column(db, f"SELECT id FROM scans WHERE container_id {_IN}", _json(containers))
    for table, column, ids in (
        ("scans", "id", scans),
        ("scan_awaited", "scan_id", scans),
        ("chunks", "item_id", items),
        ("refs", "item_id", items),
        ("item_principals", "item_id", items),
        ("item_principals", "principal_id", principals),
        ("changes", "item_id", items),
        ("items", "id", items),
        ("links", "id", links),
        ("link_evidence", "link_id", links),
        ("acl_principals", "container_id", containers),
        ("acl_principals", "principal_id", principals),
        ("unfinished_renames", "container_id", containers),
        ("container_parents", "container_id", containers),
        ("container_parents", "parent_id", containers),
        ("containers", "id", containers),
        ("incarnations", "container_id", containers),
        ("tombstones", "id", items | containers),
        ("group_members", "group_id", principals),
        ("group_members", "member_id", principals),
        ("member_lists", "group_id", principals),
        ("principal_closure", "group_id", principals),
        ("principal_closure", "member_id", principals),
        ("principals", "id", principals),
    ):
        db.execute(f"DELETE FROM {table} WHERE {column} {_IN}", (_json(ids),))
        if table not in ("links", "link_evidence", "chunks", "scans", "scan_awaited"):
            db.execute(f"DELETE FROM {table} WHERE {named(column)}", (prefix,))
    db.execute("DELETE FROM sync_state WHERE source = ?", (source,))


def _start_snapshot(db: sqlite3.Connection) -> None:
    db.execute("BEGIN")
    db.execute("SELECT version FROM acl_version").fetchone()  # the snapshot starts at the first read


def _bump_acl_version(db: sqlite3.Connection) -> None:
    db.execute("UPDATE acl_version SET version = version + 1")


def _excluded(db: sqlite3.Connection, admin: AdminRules, ids: set[str]) -> set[str]:
    """Those excluded by their own or an earlier id, or because all their parents are, at any depth."""
    if not admin.excluded_containers and not admin.excluded_sources:
        return set()
    parents, former = defaultdict(set), defaultdict(set)
    for id, parent in rows_at_once(db, "container_id, parent_id", "FROM container_parents"):
        parents[id].add(parent)
    for id, former_id in rows_at_once(db, "container_id, former_id", "FROM former_ids"):
        former[id].add(former_id)

    named: dict[str, bool] = {}

    def is_named(id: str) -> bool:
        if id not in named:
            named[id] = any(
                known in admin.excluded_containers or known.partition(":")[0] in admin.excluded_sources
                for known in _reachable(id, former.get)
            )
        return named[id]

    def is_excluded(id: str) -> bool:
        # Walk up, but not past an excluded one. Any other end of the line is an open ancestor.
        seen = _reachable(id, lambda at: None if is_named(at) else parents.get(at))
        return any(map(is_named, seen)) and not any(not is_named(at) and at not in parents for at in seen)

    return {id for id in ids if is_excluded(id)}


def _reachable(start: str, following: Callable[[str], Iterable[str] | None]) -> set[str]:
    seen, queue = {start}, [start]
    while queue:
        near = set(following(queue.pop()) or ()) - seen
        queue.extend(near)
        seen |= near
    return seen


def _readable_items(
    db: sqlite3.Connection, containers: frozenset[str] | _Containers, ids: Iterable[str]
) -> set[str]:
    rows = db.execute(f"SELECT id, container_id FROM items WHERE id {_IN}", (_json(ids),)).fetchall()
    readable = containers.intersection(container_id for _, container_id in rows)
    return {id for id, container_id in rows if container_id in readable}


def _appearing(db: sqlite3.Connection, containers: _Containers, principal_ids: set[str]) -> set[str]:
    """The principals named by a readable item, a change to one, or a relation a source recorded."""
    listed = _json(principal_ids)
    known = _column(db, f"SELECT id FROM principals WHERE id {_IN}", listed)
    rows = rows_at_once(
        db,
        "principal_id, container_id",
        "FROM (SELECT DISTINCT p.principal_id, i.container_id"
        " FROM item_principals p JOIN items i ON i.id = p.item_id"
        f" WHERE p.principal_id {_IN} UNION SELECT c.actor_id, i.container_id FROM changes c"
        f" JOIN items i ON i.id = c.item_id WHERE c.actor_id {_IN})",
        (listed, listed),
    )
    readable = containers.intersection(container_id for _, container_id in rows)
    found = {principal_id for principal_id, container_id in rows if container_id in readable}
    if missing := _json(known - found):
        links = [
            _link(row)
            for row in db.execute(
                f"SELECT {_LINK} FROM links WHERE basis != 'inferred' AND (src {_IN} OR dst {_IN})",
                (missing, missing),
            )
        ]
        for link in links:
            ends = {link.src, link.dst}
            needed = {*ends, *link.evidence} - (ends & known)
            if link.evidence and needed <= _readable_items(db, containers, needed):
                found |= ends
    return found & known


def _items_with_key(
    db: sqlite3.Connection, containers: frozenset[str] | _Containers, key: str | None
) -> set[str]:
    rows = db.execute("SELECT id, container_id FROM items WHERE key = ?1 OR url_key = ?1", (key,)).fetchall()
    readable = containers.intersection(container_id for _, container_id in rows)
    return {id for id, container_id in rows if container_id in readable}


def _finish_rename_step(db: sqlite3.Connection, indexes: list[ChunkIndex]) -> bool:
    """Bring the next few items of a renamed container up to date. False if there was nothing to do."""
    row = db.execute("SELECT container_id, after_id FROM unfinished_renames").fetchone()
    if row is None:
        return False
    container_id, after_id = row
    ids = [
        id
        for (id,) in db.execute(
            "SELECT id FROM items WHERE container_id = ? AND id > ? ORDER BY id LIMIT ?",
            (container_id, after_id, _RENAME_STEP),
        )
    ]
    _write_chunks(db, indexes, set(), set(ids))
    if len(ids) < _RENAME_STEP:
        db.execute("DELETE FROM unfinished_renames WHERE container_id = ?", (container_id,))
    else:
        db.execute(
            "UPDATE unfinished_renames SET after_id = ? WHERE container_id = ?", (ids[-1], container_id)
        )
    return True


def _write_chunks(
    db: sqlite3.Connection, indexes: list[ChunkIndex], new_items: set[str], quoting: set[str]
) -> None:
    """Chunk items that have no chunks, and replace those of others if what their prefix quotes changed."""
    items = _load_items(db, new_items | quoting)
    roots = _load_items(db, {item.thread_id for item in items.values() if item.thread_id})
    names = dict(
        db.execute(
            f"SELECT id, name FROM containers WHERE id {_IN}",
            (_json({item.container_id for item in items.values()}),),
        )
    )
    stored = defaultdict(list)
    for chunk in _chunks_of(db, quoting):
        stored[chunk.item_id].append(chunk)

    [(last_id,)] = db.execute("SELECT ifnull(max(seq), 0) FROM sqlite_sequence WHERE name = 'chunks'")
    old: list[Chunk] = []
    new: list[Chunk] = []
    for id, item in items.items():
        pieces = chunk_item(item, names[item.container_id], roots.get(item.thread_id or ""))
        if id in quoting:
            if [(c.start, c.prefix, c.text) for c in stored[id]] == pieces:
                continue
            old += stored[id]
        for ord, piece in enumerate(pieces):
            last_id += 1
            new.append(Chunk(last_id, id, item.container_id, ord, *piece))
    _drop_chunks(db, indexes, old)
    db.executemany(
        "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(c.id, c.item_id, c.container_id, c.ord, c.start, c.prefix, c.text) for c in new],
    )
    if new:
        for index in indexes:
            index.add(db, new)


def _drop_chunks(db: sqlite3.Connection, indexes: list[ChunkIndex], chunks: list[Chunk]) -> None:
    if chunks:
        for index in indexes:
            index.remove(db, chunks)
        db.execute(f"DELETE FROM chunks WHERE id {_IN}", (_json(c.id for c in chunks),))


def _links(
    db: sqlite3.Connection,
    containers: frozenset[str] | _Containers,
    ids: Iterable[str],
    rels: Collection[str] | None = None,
) -> list[Link]:
    """Links from or to any of these, each once. Only these relations, unless rels is None."""
    # Hidden items are dropped first, so that how much they have cannot be told from the time it takes.
    ids = set(ids)
    asked = _readable_items(db, containers, ids)
    listed = _json(ids - _column(db, f"SELECT id FROM items WHERE id {_IN}", _json(ids - asked)))
    rows = db.execute(f"SELECT {_LINK} FROM links WHERE src {_IN} OR dst {_IN} ORDER BY id", (listed, listed))
    links = [_link(row) for row in rows if rels is None or row[1] in rels]
    ends = {end for link in links for end in (link.src, link.dst)}
    readable = _readable_items(db, containers, ends.union(*(link.evidence for link in links)))
    visible = readable | _appearing(db, containers, ends - readable)
    return [
        link
        for link in links
        if link.evidence and readable.issuperset(link.evidence) and {link.src, link.dst} <= visible
    ] + _text_links(db, containers, _json(asked), rels)


def _text_links(
    db: sqlite3.Connection,
    containers: frozenset[str] | _Containers,
    listed: str,
    rels: Collection[str] | None,
) -> list[Link]:
    """Resolve references: from these items to whatever has the key, and from others to these."""
    outgoing = db.execute(
        "SELECT r.item_id, r.rel, r.basis, t.id FROM refs r JOIN items t ON t.key = r.key"
        f" WHERE r.item_id {_IN} UNION"
        " SELECT r.item_id, r.rel, r.basis, t.id FROM refs r JOIN items t ON t.url_key = r.key"
        f" WHERE r.item_id {_IN}",
        (listed, listed),
    ).fetchall()
    incoming = db.execute(
        "SELECT r.item_id, r.rel, r.basis, t.id FROM items t JOIN refs r ON r.key IN (t.key, t.url_key)"
        f" WHERE t.id {_IN}",
        (listed,),
    ).fetchall()
    found = [row for row in (*outgoing, *incoming) if rels is None or row[1] in rels]
    readable = _readable_items(db, containers, {id for src, _, _, dst in found for id in (src, dst)})
    # Reversed, so that "recorded" is written last and wins.
    strongest = {
        (src, rel, dst): basis
        for src, rel, basis, dst in sorted(found, reverse=True)
        if src != dst and src in readable and dst in readable
    }
    return [
        Link(src, rel, dst, basis, (src,), "text") for (src, rel, dst), basis in sorted(strongest.items())
    ]


def _chunks_of(db: sqlite3.Connection, item_ids: Iterable[str]) -> list[Chunk]:
    return [
        Chunk(*row)
        for row in db.execute(
            f"SELECT {_CHUNK} FROM chunks WHERE item_id {_IN} ORDER BY item_id, ord", (_json(item_ids),)
        )
    ]


def _load_items(db: sqlite3.Connection, ids: Iterable[str]) -> dict[str, Item]:
    rows = db.execute(f"SELECT {_ITEM} FROM items WHERE id {_IN}", (_json(ids),))
    return {item.id: item for item in map(_item, rows)}


def _item(row: Sequence[Any]) -> Item:
    *start, created_at, updated_at, author_id, url, thread_id, status, properties = row
    return Item(
        *start,
        _time(created_at),
        _time(updated_at),
        author_id,
        url,
        thread_id,
        status,
        json.loads(properties),
    )


def _item_row(item: Item, observed_at: float) -> tuple[Any, ...]:
    key = item.properties.get("key")
    return (
        item.id,
        item.source,
        item.container_id,
        item.kind,
        item.title,
        item.body,
        _epoch(item.created_at),
        _epoch(item.updated_at),
        item.author_id,
        item.url,
        item.thread_id,
        item.status,
        json.dumps(item.properties, sort_keys=True),
        _key(item.url and _SLACK_THREAD.sub(r"\1", item.url)),
        _key(key) if isinstance(key, str) else None,
        observed_at,
    )


def _indexed(item: Item) -> tuple[Any, ...]:
    """What a chunk or an index row may be built from."""
    return (item.kind, item.source, item.updated_at, item.container_id, item.title, item.body, item.thread_id)


def _referring(item: Item) -> tuple[Any, ...]:
    """What references are extracted from."""
    return (item.title, item.body, item.url, item.properties.get("key"), item.properties.get("linked_urls"))


def _people_on(item: Item) -> set[str]:
    owners = item.properties.get("code_owners")
    named = [
        item.author_id,
        item.properties.get("assignee"),
        item.properties.get("lead"),
        *(owners if isinstance(owners, list | tuple) else ()),
    ]
    return {id for id in named if isinstance(id, str)}


def _link(row: Sequence[str]) -> Link:
    src, rel, dst, basis, evidence, origin = row
    return Link(src, rel, dst, basis, tuple(json.loads(evidence)), origin)


def _link_row(link: Link) -> tuple[str, ...]:
    return (link.src, link.rel, link.dst, link.basis, json.dumps(link.evidence), link.origin)


# A Slack reply's URL also names its thread. Text that refers to the message is read without that part.
_SLACK_THREAD = re.compile(r"^(https://[\w.-]+\.slack\.com/archives/\w+/p\d+)\?.*")


def _key(text: str | None) -> str | None:
    return (text or "").strip().casefold() or None


def _column(db: sqlite3.Connection, sql: str, *values: Any) -> set[Any]:
    return {row[0] for row in db.execute(sql, values)}


def _json(values: Iterable[Any]) -> str:
    return json.dumps(list(values))


def _epoch(at: datetime) -> float:
    return ((at if at.tzinfo else at.replace(tzinfo=UTC)) - _EPOCH).total_seconds()


def _time(epoch: float) -> datetime:
    return _EPOCH + timedelta(seconds=epoch)  # fromtimestamp() fails before 1970 on Windows


def _window(scan: Scan) -> _Window:
    return (
        _epoch(scan.after) if scan.after else float("-inf"),
        _epoch(scan.before) if scan.before else float("inf"),
        scan.thread_id,
        scan.include_replies,
        scan.id_prefix or "",
    )


def _covers(window: _Window, id: str, thread_id: str | None, created_at: float) -> bool:
    """Whether a listing of this window would have had the item, if it still existed."""
    after, before, only_thread, include_replies, id_prefix = window
    if not (after <= created_at < before and id.startswith(id_prefix)):
        return False
    if only_thread is not None:
        return only_thread in (id, thread_id)
    return bool(include_replies) or thread_id in (None, id)


def _clean_batch(batch: SyncBatch) -> SyncBatch:
    """Replace broken characters (lone surrogates), which SQLite cannot store, in every text field."""
    return replace(
        batch,
        containers=[replace(c, name=_clean(c.name)) for c in batch.containers],
        principals=[replace(p, name=_clean(p.name)) for p in batch.principals],
        items=[_clean_item(item) for item in batch.items],
        changes=[replace(c, old=c.old and _clean(c.old), new=c.new and _clean(c.new)) for c in batch.changes],
    )


def _clean_item(item: Item) -> Item:
    properties = json.dumps(item.properties, ensure_ascii=False)
    texts = (item.title, item.body, item.url or "", item.status or "", properties)
    if all(_clean(text) is text for text in texts):
        return item
    return replace(
        item,
        title=_clean(item.title),
        body=_clean(item.body),
        url=item.url and _clean(item.url),
        status=item.status and _clean(item.status),
        properties=json.loads(_clean(properties)),
    )


def _clean(text: str) -> str:
    try:
        text.encode()
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text
