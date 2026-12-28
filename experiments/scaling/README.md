# Which storage design suits how many documents

An experiment beside the product, not part of it. It loads the same passages into several storage
designs, measures speed, size, freshness and memory, checks that each one keeps the access rule, and
models a monthly cost. Search quality is not measured here.

## Designs

| Name | What it is | State |
|---|---|---|
| `sqlite` | Indexer today: the product's `SqliteStore` and `ScopedBM25`, unchanged | built |
| `duckdb-sql` | One DuckDB file; BM25 in SQL over postings sorted by term, a second table for new postings, statistics from readable containers only | built |
| `duckdb-fts` | DuckDB's full-text extension | built, **fails** the second access check; kept to show it |
| `ducklake` | DuckLake: DuckDB-file catalog and local Parquet, the same SQL as `duckdb-sql` | built |
| `lancedb` | LanceDB with its full-text index and a prefilter on containers | built, **fails** the second access check |
| `postgres-s3` | rows in Postgres, passage text in object storage | interface only (`base.Design`), not built |
| `iceberg` | Parquet under an Iceberg catalog | interface only, not built |

Every built design cuts passages with the product's chunker and keeps one table for all containers.
The SQL designs also use the product's tokeniser; `duckdb-fts` and `lancedb` use their own.
Each design's settings are in its class (`SETTINGS`) and are copied into the raw results.

## Run

The packages go into their own environment, outside the repository. All are MIT, Apache-2.0 or
BSD-3-Clause. The DuckDB extensions (`fts`, `ducklake`, both MIT) are downloaded on first use.
From the repository's root, in PowerShell:

```powershell
$cache = "$HOME/.cache/indexer-bench/scaling"
$env:UV_CACHE_DIR = "$cache/uv-cache"
uv venv "$cache/venv" --python 3.12
uv pip install --python "$cache/venv/Scripts/python.exe" -r experiments/scaling/requirements.txt
$py = "$cache/venv/Scripts/python.exe"
& $py experiments/scaling/run.py                      # 1k and 10k documents, 3 repetitions
& $py experiments/scaling/report.py                   # tables, crossing points, SVG charts
& $py -m pytest experiments/scaling
```

`run.py` resumes: a step that finished is not run again. Sizes above 10,000 need `--allow-large`, for
example `--sizes 100000 --allow-large --reps 1`. It stops if the cache folder passes 25 GB, the disk
has under 30 GB free, or under 4 GB of memory is free. A missing package skips its design.

The data is `documents/test.parquet` of EnterpriseRAG-Bench (MIT licence), expected at
`~/.cache/indexer-bench/bench-data/erb/documents/`, or given with `--source`. Nothing else of the
benchmark is read. A size takes the documents whose ids hash lowest, so small sizes are part of large
ones. Sizes above its 511,958 distinct documents repeat them with one word in eight changed to a new
word, and are marked **made up**. Queries are two to five neighbouring words from the documents.

## What is measured

Each repetition of each design builds afresh, then uses the build in a new process.

- **Load:** seconds and processor seconds inside the design, with document reading left out; peak
  memory of the process; size of its files.
- **Cold start:** opening, then the first search, in a new process. The operating system's file cache
  is *not* emptied, so this is not a cold disk.
- **Search:** median and 95th percentile for readers of 0.1%, 10% and 100% of 1,000 containers, with
  1, 8 and 20 searches at once. A time includes working out what the reader may open.
- **Read** 20 passages by id.
- **Freshness:** from an update until search shows it, from removing an item, and from removing a
  container from a reader until search hides it.
- **Upkeep:** search time after many small writes, then after the design's scheduled upkeep.
- **Deleted words:** after which step a deleted item's words are in no file (`residue.py`).
- **Access, check 1:** a reader never gets a passage they can't open, from search or by id.
- **Access, check 2:** adding passages a reader can't open doesn't change the order they see.

The raw results are JSON lines in `results/results.jsonl`, with the machine's load before and during
each step. They hold no document text and no local paths.

## Cost

`prices.toml` holds prices (with source and date) and usage assumptions; change them there.
`cost.py` picks the cheapest listed machine that holds the measured search process and keeps up with
the measured processor time, adds a disk and a backup, and lists the language model's cost apart.
All designs are priced as self-run on the same machines. The numbers are a model, not a bill.

Charts put **passages** on the horizontal axis. Measured points are filled, estimated ones hollow.
Estimates are straight lines in passages through the measured sizes, drawn only for what grew by more than
a fifth over them; a cost whose processor time did not grow is marked "at least". Two designs within 20% of
each other are a tie; a crossing is marked only when the lead clearly changes. Designs that fail an access
check are drawn but get no crossing points.

## What is not measured, and what to keep in mind

- **Search only at the index.** The product's later ranking steps (item diversity, neighbour boost,
  meaning-based search, reranking) are left out for every design.
- **Local disk only.** No design is measured against object storage or over a network, so nothing here
  says how DuckLake or LanceDB behave on S3, or what their requests cost.
- **One machine, one process.** No replicas, no several servers sharing data, no crash recovery.
- **Writes are not measured while searches run.**
- **Containers** are 1,000 at every size and equally likely; real ones are uneven.
- **Every document is plain text of one kind:** no threads, links or history.
- **The 20-at-once times** share one Python process, as the server would.
- **SQLite's search times are from an index as a sync leaves it** (here, 200 documents a write). Its
  `compact()` is what the upkeep row calls; the product does not run it by itself, and it changes search
  time a lot at 10,000 documents. Estimates for larger sizes start from the uncompacted times.
- **Memory** includes files mapped into the process. SQLite maps at most 2 GB, and DuckDB is limited to
  4 GB, so straight-line memory estimates above those are too high.
- **Estimates** from small sizes are rough. Nothing has tested the guess that one SQLite machine stops
  at about 5 million passages.
- The deleted-words check searches files; it does not look at free disk sectors or backups. It turns
  DuckDB's compression off so that a raw search can see text.
