"""Measure the lexical index on synthetic text. Run: uv run python scripts/bench_lexical.py --help

Text is drawn from a Zipf distribution over 200,000 made-up words, with the commonest ranks being real
stopwords and one word in fifty an identifier. Queries are words drawn from that same distribution without
stopwords, so they are mostly common words: the slow case. The database is deleted afterwards.
"""
from __future__ import annotations

import argparse
import json
import platform
import random
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from indexer.lexical import STOPWORDS, ScopedBM25
from indexer.models import Caller, Chunk, Filters, Scope

VOCABULARY = 200_000
NOW = 1_780_000_000.0


class Text:
    def __init__(self, seed: int) -> None:
        self.rng = np.random.default_rng(seed)
        syllables = [c + v for c in "bcdfghklmnprstvz" for v in "aeiou"]
        names = random.Random(seed)
        words = sorted(STOPWORDS)
        seen = set(words)
        while len(words) < VOCABULARY:
            word = "".join(names.choices(syllables, k=names.randint(2, 4)))
            word += names.choice(["", "n", "s", "ing"])
            if word not in seen:
                seen.add(word)
                words.append(word)
        self.words = np.array(words, dtype=object)
        weights = 1 / (np.arange(VOCABULARY) + 2.7) ** 1.05
        self.cumulative = np.cumsum(weights / weights.sum())

    def draw(self, count: int) -> list[str]:
        ranks = np.searchsorted(self.cumulative, self.rng.random(count))
        return self.words[np.minimum(ranks, VOCABULARY - 1)].tolist()

    def chunks(self, count: int) -> list[str]:
        words = self.draw(230 * count)
        tickets = self.rng.integers(100_000, size=len(words) // 100)
        sizes = self.rng.integers(300, 1501, count)
        for i, ticket in enumerate(tickets.tolist()):
            words[100 * i] = f"ENG-{ticket}"
            words[100 * i + 50] = f"get{words[100 * i + 50].title()}ById"
        return [" ".join(words[230 * i:230 * (i + 1)])[:size] for i, size in enumerate(sizes.tolist())]

    def query(self) -> str:
        words = [w for w in self.draw(60) if w not in STOPWORDS]
        return " ".join(words[:int(self.rng.integers(2, 7))])


def build(db: sqlite3.Connection, index: ScopedBM25, text: Text, containers: int, per: int,
          batch: int) -> dict:
    db.executescript("""
        CREATE TABLE items(id TEXT PRIMARY KEY, source, container_id, kind, updated_at REAL);
        CREATE TABLE chunks(id INTEGER PRIMARY KEY, item_id, container_id, ord, start, prefix, text);
    """)
    index.create(db)
    seconds, slowest, chars, id = 0.0, 0.0, 0, 0
    for c in range(containers):
        source = ("slack", "github", "linear")[c % 3]
        name = f"{source}:c:{c}"
        for start in range(0, per, batch):
            chunks = [Chunk(id + i, f"i{id + i}", name, 0, 0, f"Title {c}", body)
                      for i, body in enumerate(text.chunks(min(batch, per - start)))]
            id += len(chunks)
            chars += sum(len(c.text) for c in chunks)
            db.executemany("INSERT INTO items VALUES(?,?,?,?,?)", [
                (c.item_id, source, name, "message" if c.id % 10 else "issue", NOW - 60 * (c.id % 500_000))
                for c in chunks])
            db.executemany("INSERT INTO chunks VALUES(?,?,?,?,?,?,?)", [
                (c.id, c.item_id, name, 0, 0, c.prefix, c.text) for c in chunks])
            began = time.perf_counter()
            index.add(db, chunks)
            db.commit()
            took = time.perf_counter() - began
            seconds, slowest = seconds + took, max(slowest, took)
        if (c + 1) % 100 == 0:
            print(f"{c + 1} containers, {seconds:.0f} s indexing", file=sys.stderr, flush=True)
    return {"chunks": id, "mean_chars": round(chars / id), "index_seconds": round(seconds, 1),
            "slowest_batch_seconds": round(slowest, 2)}


def timed(run: Callable[[], object]) -> float:
    began = time.perf_counter()
    run()
    return 1000 * (time.perf_counter() - began)


def queries(path: Path, index: ScopedBM25, text: Text, names: list[str], count: int, mmap: bool) -> dict:
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    if mmap:
        db.execute(f"PRAGMA mmap_size={2**33}").fetchone()
    recent = Filters(kinds=frozenset({"issue"}), after=datetime.fromtimestamp(NOW - 7 * 86_400, UTC))
    last = db.execute("SELECT max(id) FROM chunks").fetchone()[0]
    picker = random.Random(1)
    stopwords = f'"{text.words[0]} {text.words[1]}"'      # adjacent in some chunks, both present in most
    cases = [(f"{share:g}", share, "", Filters()) for share in (0.001, 0.01, 0.1, 1.0)]
    cases += [("1 filtered", 1.0, "", recent), ("1 phrase", 1.0, "real", Filters()),
              ("1 stopword phrase, no limit", 1.0, stopwords, Filters())]
    result = {}
    for label, share, phrase, filters in cases:
        times, cpus = [], []
        for i in range(count + 5):
            readable = frozenset(picker.sample(names, max(1, round(share * len(names)))))
            query = text.query()
            limit = 20
            if phrase == "real":        # two words that do occur next to each other
                [body] = db.execute("SELECT text FROM chunks WHERE id=?",
                                    (picker.randint(0, last),)).fetchone()
                query = f'"{" ".join(body.split()[5:7])}" {query}'
            elif phrase:
                query, limit = phrase, 1_000_000
            scope = Scope(Caller("p"), readable, 1)
            cpu = time.process_time()
            took = timed(lambda s=scope, q=query, n=limit, f=filters: index.search(db, s, q, n, f))
            if i >= 5:      # the first few only warm the file cache
                times.append(took)
                cpus.append(1000 * (time.process_time() - cpu))
        result[label] = {"p50_ms": round(float(np.percentile(times, 50)), 1),
                         "p95_ms": round(float(np.percentile(times, 95)), 1),
                         "cpu_p50_ms": round(float(np.percentile(cpus, 50)), 1),
                         "cpu_p95_ms": round(float(np.percentile(cpus, 95)), 1)}
    db.close()
    return result


def updates(db: sqlite3.Connection, index: ScopedBM25, count: int) -> dict:
    """Edit single chunks, as a webhook would: remove, add, commit."""
    last = db.execute("SELECT max(id) FROM chunks").fetchone()[0]
    picker = random.Random(2)
    times = []
    for _ in range(count):
        chunk = Chunk(*db.execute("SELECT * FROM chunks WHERE id=?", (picker.randint(0, last),)).fetchone())

        def edit(chunk: Chunk = chunk) -> None:
            index.remove(db, [chunk])
            index.add(db, [chunk])
            db.commit()
        times.append(timed(edit))
    return {"p50_ms": round(float(np.percentile(times, 50)), 1),
            "p95_ms": round(float(np.percentile(times, 95)), 1)}


def compact(db: sqlite3.Connection, index: ScopedBM25, names: list[str]) -> None:
    for name in names:
        index.compact(db, name)
        db.commit()


def megabytes(db: sqlite3.Connection, path: Path) -> int:
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return path.stat().st_size // 10**6


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--containers", type=int, default=1000)
    parser.add_argument("--per-container", type=int, default=1000)
    parser.add_argument("--batch", type=int, default=1000, help="chunks per add() call and transaction")
    parser.add_argument("--queries", type=int, default=100)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="bench_lexical_") as folder:
        path = Path(folder) / "bench.db"
        db = sqlite3.connect(path)
        db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA secure_delete=ON;"
                         "PRAGMA cache_size=-65536;")
        index, text = ScopedBM25(), Text(seed=7)

        def report(name: str, value: object) -> None:
            print(json.dumps({name: value}), flush=True)

        report("machine", {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                           "numpy": np.__version__})
        report("build", build(db, index, text, args.containers, args.per_container, args.batch))
        names = [n for n, in db.execute("SELECT DISTINCT container FROM lexical_segments")]
        text_size = db.execute("SELECT sum(length(text)+length(prefix)) FROM chunks").fetchone()[0] // 10**6
        report("size_mb", {"file": megabytes(db, path), "chunk_text": text_size})

        def segments() -> int:
            return db.execute("SELECT count(*) FROM lexical_segments").fetchone()[0]

        for mmap in (False, True):
            report(f"queries, {segments()} segments, mmap {mmap}",
                   queries(path, index, text, names, args.queries, mmap))
        report("single_chunk_edits", updates(db, index, args.queries))
        report("compact_seconds", round(timed(lambda: compact(db, index, names)) / 1000, 1))
        report("size_mb_after_compact", megabytes(db, path))
        for mmap in (False, True):
            report(f"queries, {segments()} segments, mmap {mmap}",
                   queries(path, index, text, names, args.queries, mmap))
        db.close()


if __name__ == "__main__":
    main()
