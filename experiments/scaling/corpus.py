"""Real documents from EnterpriseRAG-Bench (MIT), and made-up copies for sizes above what it has.

Only documents/test.parquet is read; nothing from the questions. Prepared samples and queries are corpus
text, so they stay in the cache folder, never in the repository.
"""
from __future__ import annotations

import json
import random
import re
from collections.abc import Iterator
from hashlib import blake2b, md5
from pathlib import Path

from base import Doc

from indexer.lexical import STOPWORDS

SOURCE = Path.home() / ".cache/indexer-bench/bench-data/erb/documents/test.parquet"
CHANGED = 8             # in a made-up copy, one distinct word in this many is changed
_WORD = re.compile(r"[^\W\d_]{3,}")


def container_of(item: str, containers: int) -> int:
    """By document id, so that the harness knows it without asking a design."""
    digest = md5(item.removeprefix("erb:").encode()).digest()
    return int.from_bytes(digest[:8], "big") % containers


def vary(text: str, copy: int) -> str:
    """The text with some words replaced by words no other copy has, so the vocabulary keeps growing."""
    letters, n = "", copy
    while n:
        n, digit = divmod(n, 26)
        letters += chr(ord("a") + digit)
    seen: dict[str, str] = {}

    def changed(match: re.Match) -> str:
        word = match[0]
        if word not in seen:
            low = word.lower()
            pick = blake2b(f"{copy}:{low}".encode(), digest_size=2).digest()[0]
            seen[word] = f"{word}q{letters}" if low not in STOPWORDS and pick % CHANGED == 0 else word
        return seen[word]

    return _WORD.sub(changed, text)


def prepare(size: int, cache: Path, source: Path = SOURCE) -> tuple[Path, int]:
    """A parquet file of the real documents this size uses, and how many there are.

    The documents are those whose id hashes lowest, so a smaller size is part of every larger one.
    """
    import duckdb

    cache.mkdir(parents=True, exist_ok=True)
    out, meta = cache / f"docs-{size}.parquet", cache / f"docs-{size}.json"
    if meta.exists():
        return out, json.loads(meta.read_text("utf-8"))["real"]
    db = duckdb.connect(config={"memory_limit": "4GB", "temp_directory": str(cache / "tmp")})
    db.execute("SET preserve_insertion_order = false")
    db.execute("CREATE TEMP TABLE chosen AS SELECT DISTINCT doc_id FROM read_parquet(?) "
               "ORDER BY md5(doc_id) LIMIT ?", [str(source), size])
    # Four ids appear twice; the longer text is kept, as the product's benchmark does.
    longest = "max_by(title, length(content)) AS title, max_by(content, length(content)) AS body"
    db.execute(f"COPY (SELECT doc_id, {longest} FROM read_parquet($source) "
               "WHERE doc_id IN (SELECT doc_id FROM chosen) GROUP BY doc_id) "
               f"TO '{out.as_posix()}' (FORMAT parquet, ROW_GROUP_SIZE 2048)", {"source": str(source)})
    [(real,)] = db.execute("SELECT count(*) FROM chosen").fetchall()
    meta.write_text(json.dumps({"real": real}), "utf-8")
    return out, real


def documents(path: Path, size: int, containers: int, max_chars: int | None = None,
              batch: int = 200) -> Iterator[list[Doc]]:
    """`size` documents in batches: the prepared ones, then varied copies of them until there are enough."""
    import pyarrow.parquet as pq

    done, copy, pending = 0, 0, []
    while done < size:
        before = done
        for group in pq.ParquetFile(path).iter_batches(batch_size=batch, columns=["doc_id", "title", "body"]):
            for row in group.to_pylist():
                if done == size:
                    break
                id, title, body = row["doc_id"], row["title"] or "", (row["body"] or "")[:max_chars]
                if copy:
                    id, title, body = f"{id}-copy{copy}", vary(title, copy), vary(body, copy)
                pending.append(Doc(id, container_of(id, containers), title, body))
                done += 1
                if len(pending) == batch:
                    yield pending
                    pending = []
        if done == before:
            raise ValueError("no documents to repeat")
        copy += 1
    if pending:
        yield pending


def queries(path: Path, containers: int, count: int = 400, seed: int = 7) -> list[tuple[str, int]]:
    """(query, container of the document it came from): two to five words that stand near each other.

    Made from the documents themselves, because the benchmark's questions are not to be read.
    """
    import pyarrow.parquet as pq

    rng = random.Random(seed)
    total = pq.ParquetFile(path).metadata.num_rows
    wanted = sorted(rng.sample(range(total), min(total, 2 * count)))
    found, offset = [], 0
    for group in pq.ParquetFile(path).iter_batches(batch_size=1000, columns=["doc_id", "body"]):
        while wanted and wanted[0] < offset + group.num_rows:
            row = group.slice(wanted.pop(0) - offset, 1).to_pylist()[0]
            words = _WORD.findall((row["body"] or "")[:20_000])
            start = rng.randrange(max(1, len(words) - 12))
            near = list(dict.fromkeys(w.lower() for w in words[start:start + 12]
                                      if w.lower() not in STOPWORDS and w.isascii()))
            if len(near) >= 2:
                chosen = rng.sample(near, min(len(near), rng.randint(2, 5)))
                found.append((" ".join(chosen), container_of(row["doc_id"], containers)))
        offset += group.num_rows
    rng.shuffle(found)
    return found[:count]
