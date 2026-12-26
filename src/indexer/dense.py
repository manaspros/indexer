"""Exact vector search over readable containers, stored in the store's SQLite file.

Each chunk has an int8 vector, scanned to pick candidates, and a float16 vector, used to score them.
The int8 rows are keyed by container, so a search reads only the containers in its scope.
"""
from __future__ import annotations

import heapq
import logging
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from .models import Chunk, Filters, Hit, Scope
from .ports import Embedder

log = logging.getLogger(__name__)

# dense_int8.key = container number << 40 | chunk id, so one container is one contiguous key range.
_CHUNK_BITS = 40
_SCAN_ROWS = 1024
_LOOKUP_ROWS = 500
_MAX_FAILURES_IN_A_ROW = 3

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS dense_model(one INTEGER PRIMARY KEY CHECK (one = 1), name TEXT, dim INTEGER)",
    "CREATE TABLE IF NOT EXISTS dense_containers(no INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE)",
    """CREATE TABLE IF NOT EXISTS dense_int8(
        key INTEGER PRIMARY KEY, chunk_id INTEGER UNIQUE, item_id TEXT, vector BLOB)""",
    "CREATE TABLE IF NOT EXISTS dense_float16(chunk_id INTEGER PRIMARY KEY, vector BLOB)",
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


class ExactDense:
    def __init__(self, embedder: Embedder | None = None) -> None:
        self.embedder = embedder

    # Updated inside the store's transaction.

    def create(self, db: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            db.execute(statement)

    def remove(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None:
        ids = [(chunk.id,) for chunk in chunks]
        for table in ("dense_int8", "dense_float16", "dense_pending"):
            db.executemany(f"DELETE FROM {table} WHERE chunk_id = ?", ids)

    def add(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None:
        """Queue chunks for embedding. No model runs here, so a sync never waits for one."""
        self.remove(db, chunks)
        db.executemany("INSERT INTO dense_pending(chunk_id, container_id) VALUES (?, ?)",
                       [(chunk.id, chunk.container_id) for chunk in chunks])

    # Run separately, on a writable connection with no open transaction.

    def embed_pending(self, db: sqlite3.Connection, batch_size: int = 64,
                      limit: int | None = None) -> EmbedReport:
        """Embed queued chunks, committing after each batch. Model failures are reported, not raised."""
        embedder = self._embedder()
        self._check_model(db, embedder.name, embedder.dim)
        if db.in_transaction:
            raise RuntimeError("embed_pending needs a connection without an open transaction")
        embedded = failures = 0
        error = None
        last_seen = (0, 0)      # each row is tried at most once per call
        budget = limit if limit is not None else float("inf")
        while budget > 0 and failures < _MAX_FAILURES_IN_A_ROW:
            rows = db.execute(
                """SELECT p.attempts, p.seq, p.chunk_id, p.container_id, c.item_id, c.prefix, c.text
                   FROM dense_pending p JOIN chunks c ON c.id = p.chunk_id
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
            for table in ("dense_model", "dense_int8", "dense_float16", "dense_pending"):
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
            for i, (_, seq, chunk_id, container_id, item_id, *_) in enumerate(rows):
                if not db.execute("DELETE FROM dense_pending WHERE seq = ?", (seq,)).rowcount:
                    continue
                db.execute("INSERT OR IGNORE INTO dense_containers(id) VALUES (?)", (container_id,))
                number, = db.execute("SELECT no FROM dense_containers WHERE id = ?",
                                     (container_id,)).fetchone()
                db.execute("INSERT INTO dense_int8 VALUES (?, ?, ?, ?)",
                           (number << _CHUNK_BITS | chunk_id, chunk_id, item_id, small[i].tobytes()))
                db.execute("INSERT INTO dense_float16 VALUES (?, ?)", (chunk_id, exact[i].tobytes()))
                saved += 1
        return saved

    # Reads. All take a Scope.

    def search(self, db: sqlite3.Connection, scope: Scope, query: str, limit: int,
               filters: Filters = Filters()) -> list[Hit]:
        if not scope.containers or limit <= 0:
            return []
        embedder = self._embedder()
        self._check_model(db, embedder.name, embedder.dim)
        return self.search_vector(db, scope, embedder.query(query), embedder.name, limit, filters)

    def search_vector(self, db: sqlite3.Connection, scope: Scope, vector: Sequence[float], model: str,
                      limit: int, filters: Filters = Filters()) -> list[Hit]:
        """Cosine similarity, best first. `model` names the embedder that produced `vector`."""
        if not scope.containers or limit <= 0:
            return []
        self._check_model(db, model, len(vector))
        query = _unit_rows([vector], 1, len(vector))[0]
        keep = max(4 * limit, 100)
        best: list[tuple[float, str, int]] = []
        for ids, items, scores in self._scan(db, scope, query, filters):
            # Keep ties at the cut, so that order never depends on where a batch ended.
            if len(scores) > keep:
                cut = np.partition(scores, -keep)[-keep]
                chosen = np.flatnonzero(scores >= cut)
            else:
                chosen = range(len(scores))
            best += [(-float(scores[i]), items[i], ids[i]) for i in chosen]
            best = heapq.nsmallest(keep, best)
        exact = self._exact_scores(db, [chunk_id for _, _, chunk_id in best], query)
        ranked = sorted((-exact[chunk_id], item_id, chunk_id) for _, item_id, chunk_id in best)
        return [Hit(chunk_id, item_id, -score) for score, item_id, chunk_id in ranked[:limit]]

    def incomplete(self, db: sqlite3.Connection, scope: Scope) -> bool:
        """Whether a readable chunk still waits for its vector. Says nothing about other containers."""
        sql = "SELECT 1 FROM dense_pending WHERE container_id = ? LIMIT 1"
        return any(db.execute(sql, (container,)).fetchone() for container in scope.containers)

    def _scan(self, db: sqlite3.Connection, scope: Scope, query: np.ndarray,
              filters: Filters) -> Iterator[tuple[list[int], list[str], np.ndarray]]:
        """Batches of readable chunks with approximate scores. Memory use does not grow with the index."""
        join, where, params = _filter_sql(filters)
        sql = f"""SELECT v.chunk_id, v.item_id, v.vector FROM dense_int8 v {join}
                  WHERE v.key BETWEEN ? AND ? {where} ORDER BY v.key"""
        buffer = np.empty((_SCAN_ROWS, len(query)), np.float32)

        def score(rows: list[tuple]) -> tuple[list[int], list[str], np.ndarray]:
            ids, items, blobs = zip(*rows, strict=True)
            batch = buffer[:len(rows)]
            np.copyto(batch, np.frombuffer(b"".join(blobs), np.int8).reshape(batch.shape))
            norms = np.sqrt(np.einsum("ij,ij->i", batch, batch))
            return list(ids), list(items), batch @ query / norms

        waiting: list[tuple] = []
        for container in sorted(scope.containers):      # batches must not depend on hidden containers
            row = db.execute("SELECT no FROM dense_containers WHERE id = ?", (container,)).fetchone()
            if row is None:
                continue
            first = row[0] << _CHUNK_BITS
            cursor = db.execute(sql, (first, first | (1 << _CHUNK_BITS) - 1, *params))
            while rows := cursor.fetchmany(_SCAN_ROWS - len(waiting)):
                waiting += rows
                if len(waiting) == _SCAN_ROWS:
                    yield score(waiting)
                    waiting = []
        if waiting:
            yield score(waiting)

    def _exact_scores(self, db: sqlite3.Connection, ids: list[int], query: np.ndarray) -> dict[int, float]:
        scores: dict[int, float] = {}
        for start in range(0, len(ids), _LOOKUP_ROWS):
            part = ids[start:start + _LOOKUP_ROWS]
            rows = db.execute(
                f"SELECT chunk_id, vector FROM dense_float16 WHERE chunk_id IN ({_marks(part)})", part)
            for chunk_id, blob in rows:
                # Scored one at a time: a matrix product can differ in the last bit with the row's position.
                scores[chunk_id] = float(np.frombuffer(blob, np.float16).astype(np.float32) @ query)
        return scores

    def _embedder(self) -> Embedder:
        if self.embedder is None:
            raise RuntimeError("no embedder configured")
        return self.embedder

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


def _filter_sql(filters: Filters) -> tuple[str, str, list[object]]:
    conditions: list[str] = []
    params: list[object] = []
    for column, allowed in (("source", filters.sources), ("kind", filters.kinds)):
        if allowed is not None:
            conditions.append(f"AND i.{column} IN ({_marks(tuple(allowed))})")
            params += sorted(allowed)
    for operator, moment in ((">=", filters.after), ("<", filters.before)):
        if moment is not None:
            conditions.append(f"AND i.updated_at {operator} ?")
            params.append(_epoch(moment))
    join = "JOIN items i ON i.id = v.item_id" if conditions else ""
    return join, " ".join(conditions), params


def _epoch(moment: datetime) -> float:
    if moment.tzinfo is None:
        raise ValueError("filter dates need a time zone")
    return moment.timestamp()
