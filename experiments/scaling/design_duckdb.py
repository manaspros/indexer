"""(b) DuckDB as one file.

duckdb-sql: BM25 written in SQL over a postings table sorted by term, with the product's tokeniser. Every
statistic (documents, average length, documents holding a term) is taken over readable containers only.
Later writes go to a small table of new postings; settle(), run from time to time, sorts them in.

duckdb-fts: DuckDB's full-text extension as its documentation shows it, incremental so that writes reach
the index. Its statistics cover the whole table, so it is expected to fail the second access check. Kept
only to show that. Writes here delete and insert: in DuckDB 2.0.1 an UPDATE leaves the index on the old
words (seen with incremental=1).
"""
from __future__ import annotations

import os
import threading
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from itertools import count
from pathlib import Path

import pyarrow as pa
from base import K1, B, Doc, Hit, Missing, passages

from indexer.lexical import STOPWORDS, tokenize

try:
    import duckdb
except ImportError as error:
    raise Missing("duckdb is not installed") from error

MEMORY_LIMIT = "4GB"
THREADS = int(os.environ.get("SCALING_THREADS", "4"))   # that of the machine the cost is priced on
EXTENSIONS = Path.home() / ".cache/indexer-bench/scaling/duckdb-ext"
# DuckDB's documentation asks for one long-lived process that owns the file; each phase here is one.
PASSAGES = "pid BIGINT, cid INTEGER, item VARCHAR, prefix VARCHAR, text VARCHAR"
POSTINGS = "term VARCHAR, cid INTEGER, pid BIGINT, len INTEGER, tf INTEGER"


def connect(path: str, folder: Path):
    """The defaults, except: a memory limit (the default is 80% of the machine), a number of threads (the
    default is every core) and a place to spill."""
    folder.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(path, config={"memory_limit": MEMORY_LIMIT, "threads": THREADS,
                                        "temp_directory": str(folder / "tmp"),
                                        "extension_directory": str(EXTENSIONS)})


def extension(db, name: str) -> None:
    try:
        db.execute(f"INSTALL {name}")
        db.execute(f"LOAD {name}")
    except duckdb.Error as error:
        raise Missing(f"the DuckDB extension {name} could not be loaded ({type(error).__name__})") from error


def rows(docs: Sequence[Doc], ids) -> tuple[pa.Table, pa.Table]:
    """Passages of these documents, and their postings."""
    cut = {name: [] for name in ("pid", "cid", "item", "prefix", "text")}
    posted = {name: [] for name in ("term", "cid", "pid", "len", "tf")}
    for doc in docs:
        for prefix, text in passages(doc):
            pid = next(ids)
            for name, value in zip(cut, (pid, doc.container, f"erb:{doc.id}", prefix, text), strict=True):
                cut[name].append(value)
            terms = tokenize(prefix) + tokenize(text)
            for term, tf in Counter(terms).items():
                for name, value in zip(posted, (term, doc.container, pid, len(terms), tf), strict=True):
                    posted[name].append(value)
    integer = {"pid": pa.int64(), "cid": pa.int32(), "len": pa.int32(), "tf": pa.int32()}
    return tuple(pa.table({n: pa.array(v, integer.get(n, pa.string())) for n, v in data.items()})
                 for data in (cut, posted))


class Tables:
    """Grants, reading by id and per-thread cursors, shared by every design that speaks DuckDB SQL."""
    prefix = ""             # schema the tables live in

    def __init__(self, db) -> None:
        self.db = db
        self._local = threading.local()

    def cursor(self):
        if not hasattr(self._local, "cursor"):
            self._local.cursor = self.db.cursor()
        return self._local.cursor

    def all(self, sql: str, values: Sequence = ()) -> list[tuple]:
        return self.cursor().execute(sql, list(values)).fetchall()

    def has(self, table: str) -> bool:
        return bool(self.all("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [table]))

    def create_grants(self) -> None:
        self.db.execute(f"CREATE TABLE IF NOT EXISTS {self.prefix}grants(reader VARCHAR, cid INTEGER)")

    def next_id(self) -> None:
        [(top,)] = self.all(f"SELECT coalesce(max(pid), -1) FROM {self.prefix}passages")
        self._ids = count(top + 1)

    def grant(self, reader: str, containers: Collection[int]) -> None:
        self.all(f"INSERT INTO {self.prefix}grants SELECT ?, unnest(?::INTEGER[])",
                 [reader, list(containers)])

    def revoke(self, reader: str, container: int) -> None:
        self.all(f"DELETE FROM {self.prefix}grants WHERE reader = ? AND cid = ?", [reader, container])

    def readable(self, reader: str) -> frozenset[int]:
        return frozenset(c for (c,) in self.all(
            f"SELECT cid FROM {self.prefix}grants WHERE reader = ?", [reader]))

    def read(self, passages: Sequence[object], containers: Collection[int]) -> dict[object, str]:
        found = self.all(
            f"SELECT pid, prefix || chr(10) || text FROM {self.prefix}passages "
            "WHERE pid IN (SELECT unnest(?::BIGINT[])) AND cid IN (SELECT unnest(?::INTEGER[]))",
            [list(passages), list(containers)])
        return dict(found)

    def settle(self) -> None:
        pass

    def close(self) -> None:
        self.db.close()


class SqlDesign(Tables):
    SETTINGS = {"memory_limit": MEMORY_LIMIT, "memory_cap_bytes": 4e9, "threads": THREADS,
                "postings": "sorted by term, cid", "bm25": "k1=0.9 b=0.4, product tokeniser",
                "statistics": "readable containers only",
                "after_load": "CHECKPOINT", "writes": "new postings in a second table",
                "settle": "rewrite postings sorted by term, CHECKPOINT"}

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        super().__init__(connect(str(folder / "index.duckdb"), folder))
        if self.has("passages"):
            self.next_id()

    def _create(self) -> None:
        for table, columns in (("passages", PASSAGES), ("postings", POSTINGS), ("recent", POSTINGS),
                               ("cstats", "cid INTEGER, n BIGINT, tokens BIGINT")):
            self.db.execute(f"CREATE TABLE {self.prefix}{table}({columns})")
        self.create_grants()
        self._ids = count()

    def _insert(self, docs: Sequence[Doc], postings: str) -> None:
        cut, posted = rows(docs, self._ids)
        for name, table, target in (("cut", cut, f"{self.prefix}passages"), ("posted", posted, postings)):
            self.db.register(name, table)
            self.db.execute(f"INSERT INTO {target} SELECT * FROM {name}")
            self.db.unregister(name)

    def _every_posting(self) -> str:
        return f"(SELECT * FROM {self.prefix}postings UNION ALL SELECT * FROM {self.prefix}recent)"

    def _count(self) -> None:
        p = self.prefix
        self.db.execute(f"DELETE FROM {p}cstats")
        self.db.execute(f"INSERT INTO {p}cstats SELECT cid, count(*), sum(len) FROM "
                        f"(SELECT pid, cid, any_value(len) AS len FROM {p}postings GROUP BY pid, cid) "
                        "GROUP BY cid")

    def load(self, batches: Iterable[Sequence[Doc]]) -> None:
        self._create()
        self.db.execute(f"CREATE TEMP TABLE staged({POSTINGS})")
        for batch in batches:
            self._insert(batch, "staged")
        self.db.execute(f"INSERT INTO {self.prefix}postings SELECT * FROM staged ORDER BY term, cid, pid")
        self.db.execute("DROP TABLE staged")
        self._count()
        self.db.execute("CHECKPOINT")

    def _delete(self, items: list[str]) -> set[int]:
        """Within a transaction. The containers touched."""
        p = self.prefix
        found = self.db.execute(f"SELECT pid, cid FROM {p}passages "
                                "WHERE item IN (SELECT unnest(?::VARCHAR[]))", [items]).fetchall()
        pids = [pid for pid, _ in found]
        for table in ("postings", "recent", "passages"):
            if pids:
                self.db.execute(f"DELETE FROM {p}{table} WHERE pid IN (SELECT unnest(?::BIGINT[]))", [pids])
        return {cid for _, cid in found}

    def _recount(self, containers: set[int]) -> None:
        p, ids = self.prefix, [list(containers)]
        chosen = "cid IN (SELECT unnest(?::INTEGER[]))"
        self.db.execute(f"DELETE FROM {p}cstats WHERE {chosen}", ids)
        self.db.execute(f"INSERT INTO {p}cstats SELECT cid, count(*), sum(len) FROM "
                        f"(SELECT pid, cid, any_value(len) AS len FROM {self._every_posting()} "
                        f"WHERE {chosen} GROUP BY pid, cid) GROUP BY cid", ids)

    def update(self, docs: Sequence[Doc]) -> None:
        self.db.execute("BEGIN")
        touched = self._delete([f"erb:{d.id}" for d in docs])
        self._insert(docs, f"{self.prefix}recent")
        self._recount(touched | {d.container for d in docs})
        self.db.execute("COMMIT")

    def remove(self, item: str) -> None:
        self.db.execute("BEGIN")
        self._recount(self._delete([item]))
        self.db.execute("COMMIT")

    def _matches(self, terms: list[str], weights: list[float]) -> tuple[str, list]:
        """SQL giving (t, w, pid, len, tf) for these terms in the containers of r, and its values."""
        # One scan per term, so that each can skip the parts of the sorted table that can't hold it.
        scans = " UNION ALL ".join(
            f"SELECT {i} AS t, ?::DOUBLE AS w, pid, len, tf FROM {self._every_posting()} "
            "WHERE term = ? AND cid IN (SELECT cid FROM r)" for i in range(len(terms)))
        return scans, [v for pair in zip(weights, terms, strict=True) for v in pair]

    def search(self, query: str, containers: Collection[int], limit: int) -> list[Hit]:
        counts = Counter(tokenize(query))
        terms = [t for t in counts if t not in STOPWORDS] or list(counts)
        if not terms or not containers:
            return []
        p, readable = self.prefix, list(containers)
        matches, values = self._matches(terms, [float(counts[t]) for t in terms])
        found = self.all(f"""
            WITH r AS MATERIALIZED (SELECT unnest(?::INTEGER[]) AS cid),
            s AS (SELECT sum(n)::DOUBLE AS n, sum(tokens) / sum(n) AS avg FROM {p}cstats
                  WHERE cid IN (SELECT cid FROM r)),
            m AS MATERIALIZED ({matches}),
            df AS (SELECT t, count(*)::DOUBLE AS df FROM m GROUP BY t),
            best AS (
                SELECT pid, sum(w * ln(1 + (s.n - df + 0.5) / (df + 0.5))
                                * tf / (tf + {K1} * ({1 - B} + {B} * len / s.avg))) AS score
                FROM m JOIN df USING (t) CROSS JOIN s GROUP BY pid ORDER BY score DESC, pid LIMIT ?)
            SELECT best.pid, item, score FROM best JOIN {p}passages USING (pid) ORDER BY score DESC, best.pid
            """, [readable, *values, limit])
        return [Hit(*row) for row in found]

    def settle(self) -> None:
        p = self.prefix
        if self.all(f"SELECT 1 FROM {p}recent LIMIT 1"):
            self.db.execute("BEGIN")
            self.db.execute(f"CREATE TABLE {p}merged AS SELECT * FROM {self._every_posting()} "
                            "ORDER BY term, cid, pid")
            self.db.execute(f"DROP TABLE {p}postings")
            self.db.execute(f"ALTER TABLE {p}merged RENAME TO postings")
            self.db.execute(f"DELETE FROM {p}recent")
            self.db.execute("COMMIT")
        self.db.execute("CHECKPOINT")

    def readable_files(self) -> None:
        """For the deleted-words probe only: without this, DuckDB compresses text past a raw search."""
        self.db.execute("SET force_compression = 'uncompressed'")

    def purge_steps(self) -> list:
        return [("CHECKPOINT", lambda: self.db.execute("CHECKPOINT")),
                ("re-sort and CHECKPOINT (the scheduled upkeep)", self.settle),
                ("copy into a new database file", lambda: copy_database(self))]


def copy_database(design) -> None:
    """DuckDB does not overwrite freed blocks, so only a new file is sure to hold no deleted text."""
    old, new = design.folder / "index.duckdb", design.folder / "fresh.duckdb"
    design.db.execute(f"ATTACH '{new.as_posix()}' AS fresh")
    design.db.execute('COPY FROM DATABASE "index" TO fresh')
    design.db.execute("DETACH fresh")
    design.close()
    new.replace(old)
    Path(f"{old}.wal").unlink(missing_ok=True)
    type(design).__init__(design, design.folder)


class FtsDesign(Tables):
    SETTINGS = {"memory_limit": MEMORY_LIMIT, "memory_cap_bytes": 4e9, "threads": THREADS,
                "create_fts_index": "defaults (porter, english, digits dropped), incremental=1",
                "match_bm25": "defaults k=1.2 b=0.75", "statistics": "whole table",
                "after_load": "CHECKPOINT"}

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        super().__init__(connect(str(folder / "index.duckdb"), folder))
        extension(self.db, "fts")
        if self.has("passages"):
            self.next_id()

    def _insert(self, docs: Sequence[Doc]) -> None:
        cut = _passages_only(docs, self._ids)
        self.db.register("cut", cut)
        self.db.execute("INSERT INTO passages SELECT * FROM cut")
        self.db.unregister("cut")

    def load(self, batches: Iterable[Sequence[Doc]]) -> None:
        self.db.execute("CREATE TABLE passages(pid BIGINT PRIMARY KEY, cid INTEGER, item VARCHAR, "
                        "prefix VARCHAR, text VARCHAR)")
        self.create_grants()
        self._ids = count()
        for batch in batches:
            self._insert(batch)
        self.db.execute("PRAGMA create_fts_index('passages', 'pid', 'prefix', 'text', incremental=1)")
        self.db.execute("CHECKPOINT")

    def update(self, docs: Sequence[Doc]) -> None:
        self.db.execute("BEGIN")
        for doc in docs:
            self.db.execute("DELETE FROM passages WHERE item = ?", [f"erb:{doc.id}"])
        self._insert(docs)
        self.db.execute("COMMIT")

    def remove(self, item: str) -> None:
        self.db.execute("DELETE FROM passages WHERE item = ?", [item])

    def search(self, query: str, containers: Collection[int], limit: int) -> list[Hit]:
        if not containers:
            return []
        found = self.all(
            "SELECT pid, item, score FROM (SELECT pid, item, fts_main_passages.match_bm25(pid, ?) AS score "
            "FROM passages WHERE cid IN (SELECT unnest(?::INTEGER[]))) "
            "WHERE score IS NOT NULL ORDER BY score DESC, pid LIMIT ?", [query, list(containers), limit])
        return [Hit(*row) for row in found]

    def readable_files(self) -> None:
        self.db.execute("SET force_compression = 'uncompressed'")

    def purge_steps(self) -> list:
        def rebuild() -> None:
            self.db.execute("PRAGMA create_fts_index('passages', 'pid', 'prefix', 'text', incremental=1, "
                            "overwrite=1)")
            self.db.execute("CHECKPOINT")
        return [("CHECKPOINT", lambda: self.db.execute("CHECKPOINT")),
                ("rebuild the full-text index and CHECKPOINT", rebuild),
                ("copy into a new database file", lambda: copy_database(self))]


def _passages_only(docs: Sequence[Doc], ids) -> pa.Table:
    """Passages without postings: the extension does its own tokenising, so ours must not be timed."""
    cut = [(next(ids), d.container, f"erb:{d.id}", prefix, text)
           for d in docs for prefix, text in passages(d)]
    columns = list(zip(*cut, strict=True)) or [[]] * 5
    types = (pa.int64(), pa.int32(), pa.string(), pa.string(), pa.string())
    names = ("pid", "cid", "item", "prefix", "text")
    return pa.table({n: pa.array(c, t) for n, c, t in zip(names, columns, types, strict=True)})
