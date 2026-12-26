# Keyword search speed at 1,000,000 chunks

Measured 2026-12-27 at commit `caf11e5` with `uv run python scripts/bench_lexical.py --queries 60`.

**The target, under 200 ms p95 for a caller who can read everything, was not met on this loaded laptop: 331 ms, or 207 ms with memory-mapped reads.** The store does not switch memory mapping on yet.

## Conditions

- Intel Core Ultra 9 185H, 32 GB of memory, Windows 11, Python 3.12.11, SQLite 3.47.1, NumPy 2.5.5.
- The laptop was under heavy load from other work: 99 to 100% CPU when sampled just after the query runs. Times on an idle machine were not measured.
- Synthetic text: 1,000 containers of 1,000 chunks, 899 characters on average, words drawn from a Zipf distribution over 200,000 made-up words. Real text may behave differently.
- Queries have up to 6 words drawn from the same distribution without stopwords, so mostly common words. 60 timed queries per row, each with a new random set of containers, limit 20.
- One `add()` and one transaction per 1,000 chunks, so each container was a single segment. Many small updates leave more segments; that was not measured at this size.

## Building

| | |
|---|---|
| Indexing 1,000,000 chunks | 1,586 s, 1.6 ms per chunk, steady throughout |
| Slowest batch of 1,000 | 13 s |
| Database file | 2.7 GB, of which 0.9 GB is chunk text |
| Editing one chunk (remove, add, commit) | 5.9 ms p50, 34 ms p95 |
| Compaction after 60 edits, all containers | 183 s |

## Queries

Wall time in ms. The memory-mapped run (`PRAGMA mmap_size`) came second, so a warmer file cache may explain part of its lead.

| Containers readable | p50 | p95 | p50, mapped | p95, mapped |
|---|---|---|---|---|
| 0.1% | 7 | 26 | 4 | 9 |
| 1% | 28 | 60 | 16 | 53 |
| 10% | 90 | 170 | 40 | 120 |
| 100% | 206 | 331 | 121 | 207 |
| 100%, filtered by kind and date | 414 | 586 | 246 | 347 |
| 100%, with a two-word exact phrase | 545 | 1,213 | 274 | 530 |
| 100%, phrase of two stopwords, no result limit | 1,194 | 1,427 | 1,055 | 1,340 |

CPU time at 100% was 141 ms p50 and 219 ms p95, or 78 and 141 ms mapped.

## Exact phrases are bounded

A query reads the text of at most 5,000 chunks to verify phrases, best-scoring first. Before this bound, the stopword phrase took 29 s at 10% of containers (93,067 chunks checked). If the bound stops the search early, `Hits.complete` is False: the count is a minimum, and a match ranked lower may be missing.
