"""Runs content sync, access sync, embedding and tidying of the index on their own schedules.

Access sync protects people, content sync only adds to the index, so they never wait for each other.
Hiding stale content is the store's job: it judges each container by when its readers were last read.
A failed or dead scheduler therefore hides content without having to do anything.
"""
from __future__ import annotations

import logging
import random
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .auth import utc_now
from .dense import EmbedReport
from .models import SyncBatch
from .ports import Connector, Store, Unfinished

log = logging.getLogger("indexer.sync")

FIRST_RETRY = timedelta(seconds=30)
LONGEST_RETRY = timedelta(hours=1)
LONGEST_UNFINISHED = timedelta(hours=1)     # until the parts a run left out are tried again
LEASE = timedelta(minutes=2)
# Sources that limit each method on its own. A wait there is about one list, and the same job reads others,
# edits and deletions among them, so it must not wait with it. `status` still says when the source named.
WAITS_PER_METHOD = {"slack"}
# Linear only: an issue moved out of the key's sight stays readable until a sweep misses it.
SWEEP_AT_LEAST_EVERY = {"linear": timedelta(hours=1)}
HEARTBEAT = 30.0                    # seconds between renewals of a running job's lease
EMBED_BATCH = 256
TIDY_WORK = 0.2                     # after this many seconds, tidying pauses to let a waiting sync write
TIDY_PAUSE = 0.05

SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_jobs (
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    last_attempt REAL,
    last_success REAL,
    failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_due REAL NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_until REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (source, kind)
)
"""


@dataclass(frozen=True)
class JobStatus:
    source: str
    kind: str                       # access, content, sweep, listen, embed, tidy
    last_attempt: datetime | None
    last_success: datetime | None
    failures: int
    last_error: str | None          # error type and HTTP status only, never the message
    next_due: datetime


class Scheduler:
    def __init__(self, path: Path, store: Store, connectors: Mapping[str, Callable[[], Connector]], *,
                 listen: Iterable[str] = (),
                 embed: Callable[[int], EmbedReport] | None = None,
                 tidy: Callable[[], Iterator[None]] | None = None,
                 content_every: timedelta = timedelta(minutes=5),
                 access_every: timedelta = timedelta(minutes=15),
                 sweep_every: timedelta = timedelta(days=1),
                 tidy_every: timedelta = timedelta(hours=1),
                 clock: Callable[[], datetime] = utc_now,
                 jitter: Callable[[], float] = random.random,
                 tick: float = 1.0) -> None:
        self._path = path
        self._store = store
        self._connectors = dict(connectors)
        self._built: dict[str, Connector] = {}
        self._build_lock = threading.Lock()
        self._embed_batch = embed
        self._tidy_steps = tidy
        self._every = {"access": access_every, "content": content_every, "embed": content_every,
                       "tidy": tidy_every, "listen": timedelta(0), "sweep": sweep_every}
        self._clock = clock
        self._jitter = jitter
        self._tick = tick
        self._owner = secrets.token_hex(8)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # Access before content, so a first run can show what it fetches.
        self._jobs = [(source, kind) for kind in ("access", "content") for source in self._connectors]
        self._jobs += [(source, "sweep") for source in self._connectors]
        self._jobs += [(source, "listen") for source in listen]
        if embed is not None:
            self._jobs.append(("local", "embed"))
        if tidy is not None:
            self._jobs.append(("local", "tidy"))
        with self._db() as db:
            db.execute(SCHEMA)
            # Everything is due at once except the sweep: a first import has no lost deletions to repair.
            db.executemany("INSERT OR IGNORE INTO sync_jobs (source, kind, next_due) VALUES (?, ?, ?)",
                           [(*job, (clock() + self._interval(*job)).timestamp() if job[1] == "sweep" else 0)
                            for job in self._jobs])

    # Running

    def run_due(self, kinds: Sequence[str] = ("access", "content", "sweep", "embed", "tidy")) -> int:
        """Run every job that is due, one after another. Returns how many ran."""
        return sum(self._run(source, kind) is not None for source, kind in self._jobs if kind in kinds)

    def run_once(self, source: str | None = None, sweep: bool = False) -> bool:
        """Run jobs now, whatever their schedule. True only if every one ran and succeeded.

        Tidying may be under way in another process: that is no failure, because no data waits for it."""
        skipped = {"listen"} if sweep else {"listen", "sweep"}
        jobs = [job for job in self._jobs
                if job[1] not in skipped and (source is None or job[0] in (source, "local"))]
        done = [(job, self._run(*job, force=True)) for job in jobs]
        return all(result or (result is None and job == ("local", "tidy")) for job, result in done)

    def start(self) -> None:
        """One thread per job, so a long import cannot delay an access sync."""
        self._stop.clear()
        for source, kind in self._jobs:
            thread = threading.Thread(target=self._loop, args=(source, kind), daemon=True,
                                      name=f"sync-{source}-{kind}")
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout)
        self._threads.clear()
        with self._db() as db:      # for jobs still blocked on a source; they stop at their next batch
            db.execute("UPDATE sync_jobs SET lease_owner = NULL, lease_until = 0 WHERE lease_owner = ?",
                       (self._owner,))

    def _loop(self, source: str, kind: str) -> None:
        while not self._stop.is_set():
            try:
                self._run(source, kind)
            except Exception as error:      # such as a locked database: the thread must outlive it
                log.error("scheduler %s %s: %s", source, kind, describe_error(error))
            self._stop.wait(self._tick)

    def _run(self, source: str, kind: str, force: bool = False) -> bool | None:
        """None if the job was not due or another process holds it, otherwise whether it succeeded."""
        slot = self._slot(source, kind)
        if not self._claim(source, kind, force):
            return None
        try:
            with self._heartbeat(source, kind):
                if kind == "embed":
                    self._embed(source, kind)
                elif kind == "tidy":
                    self._tidy()
                else:
                    self._sync(source, kind)
        except _Stopped:
            self._release(source, kind)
            return False
        except Exception as error:
            if kind == "content" and isinstance(error, Unfinished):
                # Everyone sees this time. A channel few people can open must not hold it back.
                self._store.record_sync(source, slot)
            wait = self._record_failure(source, kind, error)
            log.warning("%s %s failed: %s; next try in %ds",
                        source, kind, describe_error(error), wait.total_seconds())
            return False
        if kind == "content":
            self._store.record_sync(source, slot)
        self._record_success(source, kind, slot)
        return True

    def _interval(self, source: str, kind: str) -> timedelta:
        every = self._every[kind]
        return min(every, SWEEP_AT_LEAST_EVERY.get(source, every)) if kind == "sweep" else every

    def _slot(self, source: str, kind: str) -> datetime:
        """The fixed time this run was due. Callers see it, so it leaves out how late or long the run was:
        both depend on activity in channels they cannot open. When it changes can still hint at that."""
        every = self._interval(source, kind).total_seconds() or 1.0
        return datetime.fromtimestamp(self._clock().timestamp() // every * every, UTC)

    def _sync(self, source: str, kind: str) -> None:
        for batch in self._batches(source, kind):
            if batch.source != source:
                raise ValueError("batch from another source")
            # Another process may have disconnected the source since the last batch. A fresh lease also
            # keeps it from doing so until this batch is stored.
            if not self._renew(source, kind):
                raise _Stopped
            self._store.apply(batch)
            if self._stop.is_set():
                raise _Stopped

    def _batches(self, source: str, kind: str) -> Iterable[SyncBatch]:
        with self._build_lock:
            # One instance per source: connectors remember what they saw between calls.
            connector = self._built.get(source) or self._built.setdefault(source, self._connectors[source]())
        if kind == "content":
            return connector.sync(self._store.cursor(source), self._store.incarnation,
                                  self._store.reply_threads)
        if kind == "listen":
            return connector.listen(self._stop)
        return connector.access(sweep=kind == "sweep")

    def _embed(self, source: str, kind: str) -> None:
        assert self._embed_batch is not None
        # The queue can grow meanwhile: an import may add text faster than the model reads it.
        while (report := self._embed_batch(EMBED_BATCH)).remaining > 0:
            if report.embedded == 0:
                raise EmbeddingStuck
            if not self._renew(source, kind) or self._stop.is_set():
                raise _Stopped

    def _tidy(self) -> None:
        assert self._tidy_steps is not None
        started = time.monotonic()
        for _ in self._tidy_steps():
            if time.monotonic() - started >= TIDY_WORK:
                self._stop.wait(TIDY_PAUSE)
                started = time.monotonic()
            if self._stop.is_set():
                raise _Stopped

    # Reporting

    def status(self) -> list[JobStatus]:
        with self._db() as db:
            rows = {(r["source"], r["kind"]): r for r in db.execute("SELECT * FROM sync_jobs")}
        return [_status(rows[job]) for job in self._jobs]

    # Job state

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _claim(self, source: str, kind: str, force: bool) -> bool:
        """Take the job if it is due and free. The lease stops two processes doing the same work.

        The rest waits for one access check to end, so that readers come first. It need not succeed: one list
        a plan or token cannot read would stop every import. The store hides what has no confirmed readers."""
        now = self._clock().timestamp()
        with self._db() as db:
            taken = db.execute(
                """UPDATE sync_jobs SET lease_owner = :owner, lease_until = :until, last_attempt = :now
                   WHERE source = :source AND kind = :kind AND lease_until <= :now
                     AND (:force OR next_due <= :now)
                     AND (kind IN ('access', 'embed', 'tidy') OR EXISTS (
                           SELECT 1 FROM sync_jobs a WHERE a.source = :source AND a.kind = 'access'
                           AND (a.last_success IS NOT NULL OR a.failures > 0)))""",
                {"owner": self._owner, "until": now + LEASE.total_seconds(), "now": now,
                 "source": source, "kind": kind, "force": force})
            return taken.rowcount == 1

    @contextmanager
    def _heartbeat(self, source: str, kind: str) -> Iterator[None]:
        """Keep the lease while one step takes long: a quiet event stream, or a wait on a rate limit."""
        done = threading.Event()

        def beat() -> None:
            while not done.wait(HEARTBEAT):
                try:
                    self._renew(source, kind)
                except sqlite3.Error as error:
                    log.warning("%s %s lease: %s", source, kind, describe_error(error))
        thread = threading.Thread(target=beat, daemon=True, name=f"lease-{source}-{kind}")
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def _renew(self, source: str, kind: str) -> bool:
        """False if the job is no longer ours."""
        with self._db() as db:
            renewed = db.execute("""UPDATE sync_jobs SET lease_until = ?
                          WHERE source = ? AND kind = ? AND lease_owner = ?""",
                       ((self._clock() + LEASE).timestamp(), source, kind, self._owner))
            return renewed.rowcount == 1

    def _release(self, source: str, kind: str) -> None:
        with self._db() as db:
            db.execute("""UPDATE sync_jobs SET lease_owner = NULL, lease_until = 0
                          WHERE source = ? AND kind = ? AND lease_owner = ?""", (source, kind, self._owner))

    def _record_success(self, source: str, kind: str, slot: datetime) -> None:
        # Counted from the start, so a long import that stopped part-way goes on at once.
        now = self._clock()
        with self._db() as db:
            if kind == "content":       # the end of a first import, which leaves many small segments
                db.execute(
                    """UPDATE sync_jobs SET next_due = 0 WHERE source = 'local' AND kind = 'tidy'
                       AND EXISTS (SELECT 1 FROM sync_jobs c WHERE c.source = ? AND c.kind = 'content'
                                   AND c.last_success IS NULL)""", (source,))
            db.execute(
                """UPDATE sync_jobs SET last_success = ?, failures = 0, last_error = NULL,
                   next_due = max(?, ?), lease_owner = NULL, lease_until = 0
                   WHERE source = ? AND kind = ? AND lease_owner = ?""",
                (now.timestamp(), now.timestamp(), (slot + self._interval(source, kind)).timestamp(),
                 source, kind, self._owner))

    def _record_failure(self, source: str, kind: str, error: Exception) -> timedelta:
        now = self._clock()
        with self._db() as db:
            row = db.execute("SELECT failures FROM sync_jobs WHERE source = ? AND kind = ?",
                             (source, kind)).fetchone()
            failures = (row[0] if row else 0) + 1
            wait = self._retry_in(source, kind, failures, error)
            db.execute(
                """UPDATE sync_jobs SET failures = ?, last_error = ?, next_due = ?,
                   lease_owner = NULL, lease_until = 0 WHERE source = ? AND kind = ? AND lease_owner = ?""",
                (failures, describe_error(error), (now + wait).timestamp(), source, kind, self._owner))
        return wait

    def _retry_in(self, source: str, kind: str, failures: int, error: Exception) -> timedelta:
        if isinstance(error, Unfinished):
            return min(self._interval(source, kind), LONGEST_UNFINISHED)
        # An access sync never waits longer than its normal interval, or retries alone could pass the limit.
        longest = self._every["access"] if kind == "access" else LONGEST_RETRY
        wait = min(FIRST_RETRY * 2 ** min(failures - 1, 10), longest)
        wait = min(wait * (1 + 0.2 * self._jitter()), longest)
        # Nor does a source's own wait hold back a check of readers: its other lists may still answer, and
        # they can remove somebody. The connector sends no request that the source asked it to wait with.
        if kind in ("access", "sweep") or source in WAITS_PER_METHOD:
            return wait
        asked = getattr(error, "retry_after", None)
        if isinstance(retry_at := getattr(error, "retry_at", None), int | float):
            asked = retry_at - self._clock().timestamp()
        if isinstance(asked, int | float) and 0 < asked <= 86_400:
            wait = max(wait, timedelta(seconds=asked))
        return wait


def forget_jobs(path: Path, source: str) -> bool:
    """Drop a disconnected source's jobs, so a running server stops syncing it. False if one is under way."""
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        busy = db.execute("SELECT count(*) FROM sync_jobs WHERE source = ? AND lease_until > ?",
                          (source, utc_now().timestamp())).fetchone()[0]
        if not busy:
            db.execute("DELETE FROM sync_jobs WHERE source = ?", (source,))
        return not busy


class EmbeddingStuck(RuntimeError):
    """Chunks are waiting and none could be embedded: the model is failing."""


class _Stopped(Exception):
    """The scheduler was asked to stop part-way through a job. Not a failure."""


def database_problem(error: sqlite3.Error) -> str | None:
    """A common database failure in plain words."""
    return {
        sqlite3.SQLITE_BUSY: "the index is busy, because another indexer process is writing to it",
        sqlite3.SQLITE_LOCKED: "the index is busy, because another indexer process is writing to it",
        sqlite3.SQLITE_FULL: "the disk is full",
        sqlite3.SQLITE_READONLY: "the index file cannot be written to",
        sqlite3.SQLITE_CANTOPEN: "the index file cannot be opened",
        sqlite3.SQLITE_IOERR: "the disk failed to read or write the index file",
        sqlite3.SQLITE_CORRUPT: "the index file is damaged",
        sqlite3.SQLITE_NOTADB: "the index file is damaged",
    }.get(getattr(error, "sqlite_errorcode", 0) & 0xFF)


def rate_limit(error: Exception) -> str | None:
    """A source's refusal to answer for now, in plain words. None if the error is something else."""
    retry_at = getattr(error, "retry_at", None)
    if retry_at is None and getattr(error, "code", None) != "ratelimited":
        return None
    if retry_at is None:
        return "rate limited"
    again = datetime.fromtimestamp(retry_at, UTC)
    return f"rate limited; requests are allowed again from {again:%H:%M:%S} UTC"


def describe_error(error: Exception) -> str:
    """Messages can hold tokens, URLs and private names, so keep only the type and status."""
    if isinstance(error, Unfinished):       # its message is made to be shown
        return str(error)
    if isinstance(error, sqlite3.Error) and (reason := database_problem(error)):
        return reason
    if limited := rate_limit(error):
        return limited
    if needed := getattr(error, "needed", ""):     # names of permissions, and nothing else
        return f"{type(error).__name__}: missing permission {needed}"
    status = getattr(error, "status", None) or getattr(getattr(error, "response", None), "status_code", None)
    return type(error).__name__ + (f" {status}" if isinstance(status, int) else "")


def _status(row: sqlite3.Row) -> JobStatus:
    def when(value: float | None) -> datetime | None:
        return None if value is None else datetime.fromtimestamp(value, UTC)
    return JobStatus(row["source"], row["kind"], when(row["last_attempt"]), when(row["last_success"]),
                     row["failures"], row["last_error"], datetime.fromtimestamp(row["next_due"], UTC))
