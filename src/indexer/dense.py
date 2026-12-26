"""Exact vector search over readable containers, stored in the store's SQLite file.

Each chunk has an int8 vector, scanned to pick candidates, and a float16 vector, used to score them.
The int8 vectors are packed in blocks. A block holds chunks of one container, so a search reads only
the containers in its scope, and reads them in large pieces.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Collection, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from .models import Chunk, Filters, Hit, Hits, Scope
from .ports import Embedder

log = logging.getLogger(__name__)

_BLOCK_ROWS = 128
_LOOKUP_ROWS = 500
_MAX_FAILURES_IN_A_ROW = 3

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS dense_model(one INTEGER PRIMARY KEY CHECK (one = 1), name TEXT, dim INTEGER)",
    "CREATE TABLE IF NOT EXISTS dense_kinds(id INTEGER PRIMARY KEY, name TEXT UNIQUE)",
    # Row n of a block is chunk_ids[n], kinds[n], updated[n] and vectors[n].
    """CREATE TABLE IF NOT EXISTS dense_blocks(
        id INTEGER PRIMARY KEY, container_id TEXT NOT NULL, source TEXT NOT NULL, count INTEGER NOT NULL,
        chunk_ids BLOB, kinds BLOB, updated BLOB, vectors BLOB)""",
    # Must stay on container_id alone: with another column, a scan in id order sorts all the vectors first.
    "CREATE INDEX IF NOT EXISTS dense_blocks_container ON dense_blocks(container_id)",
    f"""CREATE INDEX IF NOT EXISTS dense_blocks_open ON dense_blocks(container_id)
        WHERE count < {_BLOCK_ROWS}""",
    """CREATE TABLE IF NOT EXISTS dense_chunks(
        chunk_id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, block_id INTEGER NOT NULL, vector BLOB)""",
    # seq identifies one add(): a vector is stored only if its row was not replaced while the model ran.
    """CREATE TABLE IF NOT EXISTS dense_pending(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, chunk_id INTEGER UNIQUE, container_id TEXT,
        attempts INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS dense_pending_container ON dense_pending(container_id)",
    "CREATE INDEX IF NOT EXISTS dense_pending_order ON dense_pending(attempts, seq)",
)


class EmbedderMismatch(RuntimeError):
    """The stored vectors came from another model. Call ExactDense.reset to embed everything again."""


@dataclass(frozen=True)
class EmbedReport:
    """For operators. `remaining` counts every container, so never show it to a caller."""
    embedded: int
    remaining: int
    error: str | None = None    # exception class only: messages can quote content


@dataclass
class _Rows:
    """The parallel arrays of a block."""
    chunk_ids: np.ndarray
    kinds: np.ndarray
    updated: np.ndarray
    vectors: np.ndarray

    @classmethod
    def load(cls, blobs: Sequence[bytes]) -> _Rows:
        ids = np.frombuffer(blobs[0], np.int64)
        return cls(ids, np.frombuffer(blobs[1], np.int32), np.frombuffer(blobs[2], np.float64),
                   np.frombuffer(blobs[3], np.int8).reshape(len(ids), -1))

    def blobs(self) -> tuple[bytes, ...]:
        return tuple(array.tobytes() for array in self._arrays())

    def take(self, index: slice | np.ndarray) -> _Rows:
        return _Rows(*(array[index] for array in self._arrays()))

    def followed_by(self, other: _Rows) -> _Rows:
        return _Rows(*map(np.concatenate, zip(self._arrays(), other._arrays(), strict=True)))

    def _arrays(self) -> tuple[np.ndarray, ...]:
        return self.chunk_ids, self.kinds, self.updated, self.vectors


class ExactDense:
    def __init__(self, embedder: Embedder, path: str | Path | None = None) -> None:
        """`path` is the store's file. Only embed_pending needs it, to open its own connection."""
        self.embedder = embedder
        self.path = path
        self.last_error: str | None = None      # for operators: class name of the last model failure

    # Updated inside the store's transaction.

    def create(self, db: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            db.execute(statement)

    def remove(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None:
        gone: dict[int, list[int]] = {}
        for chunk in chunks:
            db.execute("DELETE FROM dense_pending WHERE chunk_id = ?", (chunk.id,))
            row = db.execute("SELECT block_id FROM dense_chunks WHERE chunk_id = ?", (chunk.id,)).fetchone()
            if row:
                gone.setdefault(row[0], []).append(chunk.id)
        for block_id, ids in gone.items():
            blobs = db.execute("SELECT chunk_ids, kinds, updated, vectors FROM dense_blocks WHERE id = ?",
                               (block_id,)).fetchone()
            rows = _Rows.load(blobs)
            rows = rows.take(~np.isin(rows.chunk_ids, ids))
            if len(rows.chunk_ids):
                _update_block(db, block_id, rows)
            else:
                db.execute("DELETE FROM dense_blocks WHERE id = ?", (block_id,))
            db.executemany("DELETE FROM dense_chunks WHERE chunk_id = ?", [(id,) for id in ids])

    def add(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None:
        """Queue chunks for embedding. No model runs here, so a sync never waits for one."""
        self.remove(db, chunks)
        db.executemany("INSERT INTO dense_pending(chunk_id, container_id) VALUES (?, ?)",
                       [(chunk.id, chunk.container_id) for chunk in chunks])

    # Run separately from the store's transactions.

    def embed_pending(self, limit: int | None = None) -> int:
        """Embed up to `limit` queued chunks. Returns how many still wait: for operators, not callers.

        If the number did not fall, the model failed: see last_error, and wait before trying again."""
        if self.path is None:
            raise RuntimeError("ExactDense needs the database path to embed")
        with closing(sqlite3.connect(self.path, isolation_level=None, timeout=30)) as db:
            report = self.embed(db, limit)
        self.last_error = report.error
        return report.remaining

    def embed(self, db: sqlite3.Connection, limit: int | None = None, batch_size: int = 64) -> EmbedReport:
        """embed_pending on a given writable connection. Commits after each batch.
        Model failures are reported, not raised."""
        embedder = self.embedder
        self._check_model(db, embedder.name, embedder.dim)
        if db.in_transaction:
            raise RuntimeError("embedding needs a connection without an open transaction")
        embedded = failures = 0
        error = None
        last_seen = (0, 0)
        budget = limit if limit is not None else float("inf")
        while budget > 0 and failures < _MAX_FAILURES_IN_A_ROW:
            rows = db.execute(
                """SELECT p.attempts, p.seq, p.chunk_id, p.container_id, c.item_id,
                          i.source, i.kind, i.updated_at, c.prefix, c.text
                   FROM dense_pending p JOIN chunks c ON c.id = p.chunk_id JOIN items i ON i.id = c.item_id
                   WHERE (p.attempts, p.seq) > (?, ?) ORDER BY p.attempts, p.seq LIMIT ?""",
                (*last_seen, int(min(batch_size, budget)))).fetchall()
            if not rows:
                break
            # Chunks that failed before go one at a time, so one bad text cannot hold back its batch.
            fresh = [row for row in rows if row[0] == 0]
            rows = fresh or rows[:1]
            last_seen = rows[-1][:2]
            budget -= len(rows)
            texts = [f"{prefix}\n{text}" if prefix else text for *_, prefix, text in rows]
            try:
                vectors = _unit_rows(embedder.documents(texts), len(rows), embedder.dim)
            except Exception as exc:
                error = type(exc).__name__
                log.warning("embedding %d chunks failed: %s", len(rows), error)
                with db:
                    db.executemany("UPDATE dense_pending SET attempts = attempts + 1 WHERE seq = ?",
                                   [(row[1],) for row in rows])
                failures += 1
                if fresh:       # likely an outage, not one bad text
                    break
                continue
            failures = 0
            embedded += self._save(db, embedder, rows, vectors)
        remaining = db.execute("SELECT count(*) FROM dense_pending").fetchone()[0]
        return EmbedReport(embedded, remaining, error)

    def reset(self, db: sqlite3.Connection) -> None:
        """Drop all vectors and queue every chunk again, to change the model."""
        with db:
            db.execute("BEGIN IMMEDIATE")
            for table in ("dense_model", "dense_blocks", "dense_chunks", "dense_pending"):
                db.execute(f"DELETE FROM {table}")
            db.execute("""INSERT INTO dense_pending(chunk_id, container_id)
                          SELECT id, container_id FROM chunks""")

    def _save(self, db: sqlite3.Connection, embedder: Embedder, rows: list[tuple],
              vectors: np.ndarray) -> int:
        small, exact = _to_int8(vectors), vectors.astype(np.float16)
        saved = 0
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO dense_model VALUES (1, ?, ?)", (embedder.name, embedder.dim))
            self._check_model(db, embedder.name, embedder.dim)
            groups: dict[tuple[str, str], list[int]] = {}
            for i, (_, seq, _, container_id, _, source, *_) in enumerate(rows):
                if db.execute("DELETE FROM dense_pending WHERE seq = ?", (seq,)).rowcount:
                    groups.setdefault((container_id, source), []).append(i)
            for (container_id, source), group in groups.items():
                new = _Rows(np.array([rows[i][2] for i in group], np.int64),
                            np.array([_kind_id(db, rows[i][6]) for i in group], np.int32),
                            np.array([rows[i][7] for i in group], np.float64), small[group])
                block_of = _append(db, container_id, source, new)
                db.executemany("INSERT INTO dense_chunks VALUES (?, ?, ?, ?)",
                               [(rows[i][2], rows[i][4], block_of[rows[i][2]], exact[i].tobytes())
                                for i in group])
                saved += len(group)
        return saved

    # Reads. All take a Scope.

    def search(self, db: sqlite3.Connection, scope: Scope, query: str, limit: int,
               filters: Filters = Filters()) -> Hits:
        if not scope.containers or limit <= 0:
            return Hits()
        self._check_model(db, self.embedder.name, self.embedder.dim)
        return self.search_vector(db, scope, self.embedder.query(query), limit, filters)

    def search_vector(self, db: sqlite3.Connection, scope: Scope, vector: Sequence[float], limit: int,
                      filters: Filters = Filters(), only: Collection[int] | None = None) -> Hits:
        """Cosine similarity to a vector from self.embedder, best first. `only` narrows to those chunk ids."""
        if not scope.containers or limit <= 0:
            return Hits()
        self._check_model(db, self.embedder.name, self.embedder.dim)
        query = _unit_rows([vector], 1, self.embedder.dim)[0]
        ids, scores = self._scan(db, scope, query, filters, only)
        keep = max(4 * limit, 100)
        if len(ids) > keep:
            # Ties at the cut all stay, so that the order never depends on where a vector is stored.
            ids = ids[scores >= np.partition(scores, -keep)[-keep]]
        ranked = sorted(self._rescored(db, ids.tolist(), query), key=lambda hit: (-hit.score, hit.chunk_id))
        return Hits(ranked[:limit])

    def incomplete(self, db: sqlite3.Connection, scope: Scope) -> bool:
        """Whether a readable chunk still waits for its vector. Says nothing about other containers."""
        sql = "SELECT 1 FROM dense_pending WHERE container_id = ? LIMIT 1"
        return any(db.execute(sql, (container,)).fetchone() for container in scope.containers)

    def _scan(self, db: sqlite3.Connection, scope: Scope, query: np.ndarray, filters: Filters,
              only: Collection[int] | None) -> tuple[np.ndarray, np.ndarray]:
        """Approximate scores of all readable chunks. Holds one block and 12 bytes per chunk in memory."""
        sql = "SELECT chunk_ids, kinds, updated, vectors FROM dense_blocks WHERE container_id = ?"
        sources = sorted(filters.sources) if filters.sources is not None else []
        if filters.sources is not None:
            sql += f" AND source IN ({_marks(sources)})"
        wanted = None if only is None else np.array(sorted(only), np.int64)
        allowed_kinds = None
        if filters.kinds is not None:
            allowed_kinds = [id for id, name in db.execute("SELECT id, name FROM dense_kinds")
                             if name in filters.kinds]
        after, before = _epoch(filters.after), _epoch(filters.before)

        buffer = np.empty((_BLOCK_ROWS, len(query)), np.float32)
        found_ids: list[np.ndarray] = [np.empty(0, np.int64)]
        found_scores: list[np.ndarray] = [np.empty(0, np.float32)]
        for container in sorted(scope.containers):
            for blobs in db.execute(sql + " ORDER BY id", (container, *sources)):
                rows = _Rows.load(blobs)
                keep = np.ones(len(rows.chunk_ids), bool)
                if wanted is not None:
                    keep &= np.isin(rows.chunk_ids, wanted)
                if allowed_kinds is not None:
                    keep &= np.isin(rows.kinds, allowed_kinds)
                if after is not None:
                    keep &= rows.updated >= after
                if before is not None:
                    keep &= rows.updated < before
                if not keep.any():
                    continue
                batch = buffer[:len(keep)]
                np.copyto(batch, rows.vectors)
                scores = batch @ query / np.sqrt(np.einsum("ij,ij->i", batch, batch))
                found_ids.append(rows.chunk_ids[keep])
                found_scores.append(scores[keep])
        return np.concatenate(found_ids), np.concatenate(found_scores)

    def _rescored(self, db: sqlite3.Connection, ids: list[int], query: np.ndarray) -> list[Hit]:
        hits: list[Hit] = []
        for start in range(0, len(ids), _LOOKUP_ROWS):
            part = ids[start:start + _LOOKUP_ROWS]
            rows = db.execute(f"""SELECT chunk_id, item_id, vector FROM dense_chunks
                                  WHERE chunk_id IN ({_marks(part)})""", part)
            for chunk_id, item_id, blob in rows:
                # One at a time: a matrix product can differ in the last bit with the row's position.
                vector = np.frombuffer(blob, np.float16).astype(np.float32)
                hits.append(Hit(chunk_id, item_id, float(vector @ query)))
        return hits

    def _check_model(self, db: sqlite3.Connection, name: str, dim: int) -> None:
        stored = db.execute("SELECT name, dim FROM dense_model").fetchone()
        if stored and stored != (name, dim):
            raise EmbedderMismatch(f"index holds {stored[0]} ({stored[1]}), not {name} ({dim})")


def _unit_rows(vectors: Sequence[Sequence[float]], count: int, dim: int) -> np.ndarray:
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.shape != (count, dim):
        raise ValueError(f"expected {count} vectors of {dim} dimensions, got shape {matrix.shape}")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or not norms.all():
        raise ValueError("a vector is zero or not finite")
    return matrix / norms


def _to_int8(vectors: np.ndarray) -> np.ndarray:
    """Each vector uses its own scale. Search divides by the norm, so the scale need not be stored."""
    return np.round(vectors * (127 / np.abs(vectors).max(axis=1, keepdims=True))).astype(np.int8)


def _marks(values: Sequence[object]) -> str:
    return ",".join("?" * len(values))


def _kind_id(db: sqlite3.Connection, name: str) -> int:
    db.execute("INSERT OR IGNORE INTO dense_kinds(name) VALUES (?)", (name,))
    return db.execute("SELECT id FROM dense_kinds WHERE name = ?", (name,)).fetchone()[0]


def _append(db: sqlite3.Connection, container_id: str, source: str, new: _Rows) -> dict[int, int]:
    """Fill the container's unfinished blocks, then start new ones. Returns the block of each chunk."""
    block_of: dict[int, int] = {}
    while len(new.chunk_ids):
        row = db.execute(
            f"""SELECT id, chunk_ids, kinds, updated, vectors FROM dense_blocks
                WHERE container_id = ? AND count < {_BLOCK_ROWS} AND source = ? ORDER BY id LIMIT 1""",
            (container_id, source)).fetchone()
        old = _Rows.load(row[1:]) if row else new.take(slice(0))
        added = new.take(slice(_BLOCK_ROWS - len(old.chunk_ids)))
        new = new.take(slice(len(added.chunk_ids), None))
        rows = old.followed_by(added)
        if row:
            block_id = row[0]
            _update_block(db, block_id, rows)
        else:
            block_id = db.execute(
                """INSERT INTO dense_blocks(container_id, source, count, chunk_ids, kinds, updated, vectors)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (container_id, source, len(rows.chunk_ids), *rows.blobs())).lastrowid
        block_of |= dict.fromkeys(added.chunk_ids.tolist(), block_id)
    return block_of


def _update_block(db: sqlite3.Connection, block_id: int, rows: _Rows) -> None:
    db.execute("""UPDATE dense_blocks SET count = ?, chunk_ids = ?, kinds = ?, updated = ?, vectors = ?
                  WHERE id = ?""", (len(rows.chunk_ids), *rows.blobs(), block_id))


def _epoch(moment: datetime | None) -> float | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        raise ValueError("filter dates need a time zone")
    return moment.timestamp()
