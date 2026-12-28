"""(c) DuckLake: a catalog in a local DuckDB file (its documented choice for one process) and Parquet files.

The same SQL and statistics as duckdb-sql. After a load, adjacent files are merged, as the maintenance
documentation advises. Writes of up to 10 rows stay inlined in the catalog, which is the default; new
postings go to their own table. settle() moves them into the sorted table and runs CHECKPOINT, the
documentation's one call for all upkeep.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from base import Doc
from design_duckdb import MEMORY_LIMIT, POSTINGS, THREADS, SqlDesign, Tables, connect, extension


class DuckLakeDesign(SqlDesign):
    prefix = "lake."
    SETTINGS = {"memory_limit": MEMORY_LIMIT, "memory_cap_bytes": 4e9, "threads": THREADS,
                "catalog": "DuckDB file", "search": "one scan of the postings for all words",
                "data": "local Parquet, default compression and target file size",
                "postings": "SET SORTED BY (term, cid)", "data_inlining_row_limit": "default (10)",
                "after_load": "ducklake_merge_adjacent_files", "settle": "CHECKPOINT",
                "bm25": "k1=0.9 b=0.4, product tokeniser", "statistics": "readable containers only"}

    def __init__(self, folder: Path) -> None:
        Tables.__init__(self, connect(":memory:", folder))
        extension(self.db, "ducklake")
        catalog, data = (folder / "catalog.ducklake").as_posix(), (folder / "data").as_posix()
        self.db.execute(f"ATTACH 'ducklake:{catalog}' AS lake (DATA_PATH '{data}')")
        if self.all("SELECT 1 FROM duckdb_tables() WHERE database_name = 'lake' AND table_name = 'passages'"):
            self.next_id()
            self._has_recent = bool(self.all("SELECT 1 FROM lake.recent LIMIT 1"))

    def _every_posting(self) -> str:
        # An empty second table still costs a scan of its own, so it is left out.
        return super()._every_posting() if self._has_recent else "lake.postings"

    def _matches(self, terms: list[str], weights: list[float]) -> tuple[str, list]:
        """One scan for all words: every extra scan of Parquet files costs more than skipping saves."""
        marks = ",".join("?" * len(terms))
        sql = (f"SELECT t, w, pid, len, tf FROM {self._every_posting()} JOIN "
               "(SELECT unnest(?::INTEGER[]) AS t, unnest(?::VARCHAR[]) AS term, unnest(?::DOUBLE[]) AS w) "
               f"USING (term) WHERE term IN ({marks}) AND cid IN (SELECT cid FROM r)")
        return sql, [list(range(len(terms))), terms, weights, *terms]

    def update(self, docs: Sequence[Doc]) -> None:
        self._has_recent = True
        super().update(docs)

    def load(self, batches: Iterable[Sequence[Doc]]) -> None:
        self._has_recent = False
        self._create()
        self.db.execute("ALTER TABLE lake.postings SET SORTED BY (term, cid)")
        self.db.execute(f"CREATE TEMP TABLE staged({POSTINGS})")
        self.db.execute("CREATE TEMP TABLE staged_passages AS SELECT * FROM lake.passages")
        for batch in batches:       # staged, so that the lake gets a few large files, not one per batch
            self._stage(batch)
        self.db.execute("INSERT INTO lake.passages SELECT * FROM staged_passages ORDER BY pid")
        self.db.execute("INSERT INTO lake.postings SELECT * FROM staged ORDER BY term, cid, pid")
        self.db.execute("DROP TABLE staged")
        self.db.execute("DROP TABLE staged_passages")
        self._count()
        self.db.execute("CALL ducklake_merge_adjacent_files('lake')")

    def _stage(self, batch: Sequence[Doc]) -> None:
        real, self.prefix = self.prefix, "temp.main.staged_"
        try:
            self._insert(batch, "staged")
        finally:
            self.prefix = real

    def settle(self) -> None:
        if self.all("SELECT 1 FROM lake.recent LIMIT 1"):
            self.db.execute("BEGIN")
            self.db.execute("INSERT INTO lake.postings SELECT * FROM lake.recent ORDER BY term, cid, pid")
            self.db.execute("DELETE FROM lake.recent")
            self.db.execute("COMMIT")
        self._has_recent = False
        self.db.execute("CHECKPOINT lake")

    def readable_files(self) -> None:
        self.db.execute("SET force_compression = 'uncompressed'")     # for the catalog file

    def purge_steps(self) -> list:
        def expire() -> None:
            self.db.execute("CALL ducklake_expire_snapshots('lake', older_than => now())")
            self.db.execute("CALL ducklake_cleanup_old_files('lake', cleanup_all => true)")
            self.db.execute("CALL ducklake_delete_orphaned_files('lake', cleanup_all => true)")

        def rewrite() -> None:
            self.db.execute("CALL ducklake_rewrite_data_files('lake', delete_threshold => 0)")
            expire()
        return [("CHECKPOINT (the scheduled upkeep)", self.settle),
                ("expire snapshots and clean up files", expire),
                ("rewrite_data_files(delete_threshold => 0), expire, clean up", rewrite)]
