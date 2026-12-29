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
& $py experiments/scaling/run.py                      # 1k and 10k documents, 3 repetitions, 4 cores
& $py experiments/scaling/report.py                   # tables, crossing points, SVG charts
& $py -m pytest experiments/scaling
```

`run.py` resumes: a step that finished is not run again, unless the settings, the processor cores, the
product's last commit under `src/` or a package version changed. Sizes above 10,000 need `--allow-large`, for
example `--sizes 100000 500000 --allow-large --reps 1`. A missing package skips its design.

**Limits.** The cache folder stays under 25 GB, the disk keeps 30 GB free and 4 GB of memory stays free.
Before each step the expected disk and memory are checked. A design that would cross a limit, or does by its
own use while running, is recorded as "did not fit", and the run goes on. Where **other programs** hold the
memory, the run waits and tries again for up to half an hour, then stops without that record and keeps the
clean copy; the console names the largest programs. A clean copy of each build is kept until its measurements
are done, so a stop does not mean loading again; where there is no room for the copy, only that design is
rebuilt. One design's data is on disk at a time, only folders this program made are deleted, and a worker
whose runner is gone stops by itself. `duckdb-fts` is left out from 500,000 documents: it fails an access
check already.

The data is `documents/test.parquet` of EnterpriseRAG-Bench (MIT licence), expected at
`~/.cache/indexer-bench/bench-data/erb/documents/`, or given with `--source`. Nothing else of the
benchmark is read. A size takes the documents whose ids hash lowest, so small sizes are part of large
ones. Sizes above its 511,958 distinct documents repeat them with one word in eight changed to a new
word, and are marked **made up**. Queries are two to five neighbouring words from the documents.

## What is measured

Each repetition of each design builds afresh, then uses the build in a new process. Every process is held to
the same `--threads` processor cores (default 4): those named by `--cores`, else the fastest found by a short
probe and kept in the cache folder. On a laptop that mixes core types, check the choice, or name them: on
the laptop these runs use, `--cores 10 12 14 16`.

- **Load** and **disk:** seconds, processor seconds, peak memory and bytes. *Passages and index only* is
  what every design holds. SQLite's *whole store* also has whole documents, access tables and history;
  both are shown, and the charts and cost compare the first. The index alone is built after the whole store is
  deleted, so the two are never on disk together; each is checked against the limits before loading.
- **Cold start:** opening, then the first search, in a new process. The operating system's file cache
  is *not* emptied, so this is not a cold disk.
- **Search:** median, 95th percentile and processor time for readers of 0.1%, 10% and 100% of 1,000
  containers, with 1, 8 and 20 searches at once, twice: **as loaded**, and **after upkeep**, with the time
  the upkeep took. The searches at once start together and stay that many until the last timed one ends: 200,
  400 and 600 timed searches at 1, 8 and 20, fewer where 45 s runs out. The lowest and highest 95th
  percentile of the run's fifths are shown. Charts and cost use after upkeep. A time includes working out what the reader may open.
- **Read** 20 passages by id.
- **Freshness:** from an update until search shows it, from removing an item, and from removing a
  container from a reader until search hides it.
- **Many small writes:** search time after them, and after upkeep again. Reported apart from the above.
- **Deleted words:** after which step a deleted item's words are in no file (`residue.py`).
- **Access:** three checks, each before and after upkeep, against the harness's own reader lists, never
  the design's: a reader never gets a passage they can't open, from search or by id, and a design that
  says a reader may open more than was granted fails; adding passages a reader can't open doesn't change
  the order they see; a container taken from a reader stops showing.

SQLite's upkeep is the product's own, `indexer.app._tidy`, called and not copied, without the pauses its
scheduler makes. Where the product has no such function, as in the runs recorded here, SQLite's "after upkeep"
equals "as loaded".

Raw results are JSON lines, with the machine's load before and during each step. They hold no document
text and no local paths.

- `results/proof-1k.jsonl`: one repetition at 1,000 documents with this version of the harness. It shows
  that the harness works; one repetition on a busy laptop is not a measurement. It was made before the searches
  at once, the choice of cores and the cost rule below last changed.
- `results/round1.jsonl`: an earlier version of the harness, three repetitions at 1,000 and 10,000, all
  cores, and SQLite after its optional `compact()`. **The SQLite rows there were rerun in a separate
  session**, so do not read small differences between SQLite and the others from that file. Its format is
  not read by today's `report.py`.

## Cost

`prices.toml` holds prices (with source and date) and usage assumptions; change them there.
A design has a price only if it meets a stated limit: **95th percentile under 1 s at peak load on one
machine**; otherwise the table says "does not work at this size" and why. It is priced as that machine, plus a
standby from 100 people (**assumed**), with disks and a backup. Only machines with at most as many vCPUs as
the cores measured are priced (a laptop core is assumed to be like a vCPU); one with fewer must meet the limit
with every time slowed in that proportion, the most it could be. Searches come from an **assumed mix**: 60% by
readers of 0.1% of containers, 30% of 10%, 10% of all. Designs that cost the same are listed as such: choose
on speed, access and upkeep. The language model's cost is listed apart. All designs are priced as self-run.
The numbers are a model, not a bill.

Charts put **passages** on the horizontal axis. Measured points are filled, estimated ones hollow.
Estimates are straight lines in passages through the measured sizes, no further than 10 times the largest
measured one, drawn only for what grew by more than a fifth; a cost that rests on a value that did not grow
is marked "at least". Estimated memory stops at a design's configured limit, where it has one. Two designs are a tie, with
no crossing point, when they are within 20% or their repetitions overlap. Designs that fail an access check
are drawn but get no crossing points.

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
- **SQLite's search times are from an index as a sync leaves it** (here, 200 documents a write).
- **Memory** includes files mapped into the process. Configured limits: SQLite maps at most 2 GB, DuckDB
  has 4 GB. LanceDB's caches are given 3 GB and 1 GB, but no limit on the whole process was found, so its
  estimate is not capped.
- **Estimates** from small sizes are rough, and say nothing about what happens once data no longer fits
  in memory.
- The deleted-words check searches files; it does not look at free disk sectors or backups. It turns
  DuckDB's compression off so that a raw search can see text.
