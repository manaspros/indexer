"""(d) LanceDB embedded: one table, its own full-text index, scalar indexes for the filters.

Containers are filtered before the search (prefilter). Its BM25 statistics cover the whole table, so it is
expected to fail the second access check. New rows are searched by a flat scan until optimize() adds them
to the indexes; settle() calls it, as the documentation advises doing from time to time.
"""
from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import timedelta
from itertools import count
from pathlib import Path

import pyarrow as pa
from base import Doc, Hit, Missing, passages

try:
    import lancedb
except ImportError as error:
    raise Missing("lancedb is not installed") from error

SCHEMA = pa.schema([("pid", pa.int64()), ("cid", pa.int32()), ("item", pa.string()), ("text", pa.string())])
GRANTS = pa.schema([("reader", pa.string()), ("cid", pa.int32())])


GIB = 2**30
INDEX_CACHE, METADATA_CACHE = 3 * GIB, GIB     # the defaults are 6 GB and 1 GB


def _numbers(values: Collection[int]) -> str:
    return ",".join(map(str, sorted(values)))


class LanceDesign:
    SETTINGS = {"fts_index": "create_fts_index defaults: simple tokeniser, English stemming and stopwords, "
                             "no positions",
                "scalar_indexes": "cid BITMAP, pid BTREE, item BTREE", "prefilter": True,
                "after_load": "optimize()", "settle": "optimize()", "statistics": "whole table",
                "memory_cap_bytes": INDEX_CACHE + METADATA_CACHE,
                "memory_limit": "session caches: 3 GiB index, 1 GiB metadata; LANCE_MEM_POOL_SIZE 4 GiB "
                                "(its effect not verified); no limit on the whole process"}

    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.db_session = lancedb.Session(index_cache_size_bytes=INDEX_CACHE,
                                          metadata_cache_size_bytes=METADATA_CACHE)
        self.db = lancedb.connect(folder / "lance", session=self.db_session)
        if "passages" in self.db.list_tables().tables:
            self._open()
            top = self.table.search().select(["pid"]).limit(None).to_arrow()["pid"].to_pylist()
            self._ids = count(max(top, default=-1) + 1)

    def _open(self) -> None:
        self.table = self.db.open_table("passages")
        self.grants = self.db.open_table("grants")

    def _rows(self, docs: Sequence[Doc]) -> pa.Table:
        rows = [{"pid": next(self._ids), "cid": d.container, "item": f"erb:{d.id}",
                 "text": f"{prefix}\n{text}"} for d in docs for prefix, text in passages(d)]
        return pa.Table.from_pylist(rows, schema=SCHEMA)

    def load(self, batches: Iterable[Sequence[Doc]]) -> None:
        self.db.create_table("passages", schema=SCHEMA)
        self.db.create_table("grants", schema=GRANTS)
        self._open()
        self._ids = count()
        for batch in batches:
            self.table.add(self._rows(batch))
        self.table.create_fts_index("text")
        self.table.create_scalar_index("cid", index_type="BITMAP")
        self.table.create_scalar_index("pid")
        self.table.create_scalar_index("item")
        self.table.optimize()

    def grant(self, reader: str, containers: Collection[int]) -> None:
        rows = [{"reader": reader, "cid": c} for c in containers]
        self.grants.add(pa.Table.from_pylist(rows, schema=GRANTS))

    def revoke(self, reader: str, container: int) -> None:
        self.grants.delete(f"reader = '{reader}' AND cid = {int(container)}")

    def readable(self, reader: str) -> frozenset[int]:
        found = self.grants.search().where(f"reader = '{reader}'").limit(None).to_arrow()
        return frozenset(found["cid"].to_pylist())

    def search(self, query: str, containers: Collection[int], limit: int) -> list[Hit]:
        if not containers:
            return []
        found = (self.table.search(query, query_type="fts")
                 .where(f"cid IN ({_numbers(containers)})", prefilter=True)
                 .select(["pid", "item", "_score"]).limit(limit).to_list())
        return [Hit(r["pid"], r["item"], r["_score"]) for r in found]

    def read(self, ids: Sequence[object], containers: Collection[int]) -> dict[object, str]:
        if not ids or not containers:
            return {}
        where = f"pid IN ({_numbers(ids)}) AND cid IN ({_numbers(containers)})"
        found = self.table.search().where(where).select(["pid", "text"]).limit(None).to_list()
        return {r["pid"]: r["text"] for r in found}

    def _delete(self, items: Sequence[str]) -> None:
        self.table.delete("item IN ({})".format(",".join(f"'{i}'" for i in items)))

    def update(self, docs: Sequence[Doc]) -> None:
        self._delete([f"erb:{d.id}" for d in docs])
        self.table.add(self._rows(docs))

    def remove(self, item: str) -> None:
        self._delete([item])

    def settle(self) -> None:
        self.table.optimize()

    def purge_steps(self) -> list:
        return [("optimize() (the scheduled upkeep)", self.settle),
                ("optimize(cleanup_older_than=0, delete_unverified=True)",
                 lambda: self.table.optimize(cleanup_older_than=timedelta(0), delete_unverified=True)),
                ("compact_files(materialize_deletions_threshold=0), then clean up", self._rewrite)]

    def _rewrite(self) -> None:
        self.table.to_lance().optimize.compact_files(materialize_deletions=True,
                                                     materialize_deletions_threshold=0.0)
        self.table.checkout_latest()
        self.table.optimize(cleanup_older_than=timedelta(0), delete_unverified=True)

    def close(self) -> None:
        pass
