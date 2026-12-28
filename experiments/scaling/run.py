"""Measure every design at every size, one process at a time, resuming where an earlier run stopped.

    python experiments/scaling/run.py                      1k and 10k documents, 3 repetitions
    python experiments/scaling/run.py --sizes 100000 --allow-large
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import limits
import psutil
from corpus import SOURCE, prepare
from designs import DESIGNS
from results import Results

HERE = Path(__file__).parent
RESULTS = HERE / "results" / "results.jsonl"
SMALL = 10_000
# Bytes a built design took per document at 10,000 documents, until a larger size has been measured.
DISK_PER_DOC = {"sqlite": 32_000, "duckdb-sql": 10_000, "duckdb-fts": 5_000, "ducklake": 8_000,
                "lancedb": 9_000}
MEMORY_CAP = {"sqlite": 2**31 + 2**26, "duckdb-sql": 4e9, "duckdb-fts": 4e9, "ducklake": 4e9,
              "lancedb": 4 * 2**30}


def machine(cache: Path) -> dict:
    return {"cpu_percent": psutil.cpu_percent(interval=2), "cores": psutil.cpu_count(),
            "memory_free_bytes": psutil.virtual_memory().available,
            "memory_total_bytes": psutil.virtual_memory().total,
            "disk_free_bytes": shutil.disk_usage(cache).free, "system": platform.platform(),
            "processor": platform.processor(), "python": platform.python_version(),
            "at": datetime.now(UTC).isoformat(timespec="seconds")}


def versions() -> dict:
    from importlib.metadata import PackageNotFoundError, version
    found = {}
    for name in ("duckdb", "lancedb", "pyarrow", "numpy"):
        try:
            found[name] = version(name)
        except PackageNotFoundError:
            found[name] = None
    return found


class Stopped(RuntimeError):
    """A limit was crossed. The whole run ends."""


def work(command: list[str], cache: Path) -> tuple[int, list[dict], str]:
    """Run one worker, watching the limits. Its exit code, records and last error line."""
    with tempfile.TemporaryFile("w+", encoding="utf-8") as out, \
            tempfile.TemporaryFile("w+", encoding="utf-8") as errors:
        child = subprocess.Popen(command, stdout=out, stderr=errors)
        looked, walked, busy = time.monotonic(), 0.0, []
        psutil.cpu_percent()
        while child.poll() is None:
            time.sleep(1)
            walk = time.monotonic() - walked > 30
            if walk:
                walked = time.monotonic()
            crossed = limits.check(cache, walk=walk)
            if crossed:
                child.kill()
                child.wait()
                raise Stopped(crossed)
            if time.monotonic() - looked > 5:
                looked = time.monotonic()
                busy.append(psutil.cpu_percent())
        out.seek(0)
        records = [json.loads(line) for line in out.read().splitlines() if line.startswith("{")]
        errors.seek(0)
        last = (errors.read().strip().splitlines() or [""])[-1]
    if busy:
        records.append({"type": "machine_during", "cpu_percent": round(sum(busy) / len(busy), 1)})
    return child.returncode, records, last


def scrub(text: str) -> str:
    """No local paths in the raw results, which are committed."""
    for path, name in ((str(HERE.parent.parent), "<repo>"), (str(Path.home()), "~")):
        for form in (path, path.replace("\\", "/"), path.replace("\\", "\\\\")):
            text = text.replace(form, name)
    return text[:300]


# --- what fits, and what is on disk ----------------------------------------------------------------


def need(name: str, size: int, phase: str, built_bytes: int = 0, per_doc: float | None = None):
    """(disk, memory) a step is expected to take beyond what is there."""
    disk, memory = limits.expected(size, per_doc or DISK_PER_DOC.get(name, 32_000),
                                   MEMORY_CAP.get(name, 4e9))
    if phase == "copy":
        return built_bytes, 0
    if phase == "use" and built_bytes:
        disk = built_bytes // 2        # upkeep and writes
    return disk, memory


def why_not(name: str, size: int, phase: str, cache: Path, built_bytes: int = 0,
            per_doc: float | None = None) -> str | None:
    return limits.does_not_fit(*need(name, size, phase, built_bytes, per_doc), limits.folder_bytes(cache),
                               shutil.disk_usage(cache).free, psutil.virtual_memory().available)


def measured_per_doc(results: Results, name: str) -> float | None:
    """Bytes per document on disk at the largest size this design was built at."""
    sizes = {r["size"]: r["bytes"] / r["size"] for r in results.finished()
             if r["design"] == name and r["type"] == "disk" and r["size"]}
    return sizes[max(sizes)] if sizes else None


class Folders:
    """A design's data: the folder it runs in, and a clean copy of it as loaded.

    Every folder made here gets a note beside it, and only noted folders are ever deleted.
    """

    def __init__(self, built: Path, name: str) -> None:
        self.work = built / name
        self.clean = built / f"{name}-clean"
        self.built_ok, self.clean_ok = built / f"{name}.built", built / f"{name}-clean.ok"

    def make(self) -> None:
        self.drop(self.work)
        self.work.parent.mkdir(parents=True, exist_ok=True)
        note(self.work)
        self.work.mkdir()

    def keep_clean(self) -> None:
        self.drop(self.clean)
        note(self.clean)
        shutil.copytree(self.work, self.clean)
        self.clean_ok.touch()

    def restore(self) -> None:
        self.make()
        shutil.copytree(self.clean, self.work, dirs_exist_ok=True)
        self.built_ok.touch()

    def drop(self, folder: Path | None = None) -> None:
        for each in [folder] if folder else [self.work, self.clean]:
            (self.built_ok if each == self.work else self.clean_ok).unlink(missing_ok=True)
            drop(each)


def note(folder: Path) -> None:
    folder.with_name(folder.name + ".ours").touch()


def drop(folder: Path) -> None:
    mark = folder.with_name(folder.name + ".ours")
    if mark.exists():
        for each in (folder, folder.with_name(folder.name + "-index-only")):
            shutil.rmtree(each, ignore_errors=True)
        mark.unlink()


def drop_others(built: Path, keep: Folders) -> None:
    """One design's data on disk at a time: delete what this program made for any other."""
    for mark in built.glob("*.ours"):
        folder = mark.with_suffix("")
        if folder not in (keep.work, keep.clean):
            drop(folder)
            for flag in (".built", ".ok"):
                folder.with_name(folder.name + flag).unlink(missing_ok=True)


# --- the run ----------------------------------------------------------------------------------------


def run(args) -> None:
    results, cache = Results(args.results), args.cache
    cache.mkdir(parents=True, exist_ok=True)
    if crossed := limits.check(cache):
        raise Stopped(crossed)
    settings = {"containers": args.containers, "max_chars": args.max_chars, "seed": args.seed,
                "threads": args.threads, "harness": 3}
    config = hashlib.sha1(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:8]
    skipped: dict[str, str] = {}
    built = cache / "built"
    for name in args.designs:       # once, on made-up text: when deleted words leave the files
        key = {"design": name, "size": 0, "rep": 0, "phase": "purge", "config": config}
        folders = Folders(built, f"{name}-purge-{config}")
        if not results.done(key):
            folders.make()
            step(name, "purge", 0, folders.work, SOURCE, args, key, results, {}, skipped)
            folders.drop()
    too_big: set[tuple[str, int]] = set()
    for size in args.sizes:
        docs, real = prepare(size, cache / "corpus", args.source)
        for rep in range(args.reps):
            for name in args.designs:
                if name in skipped or (name, size) in too_big:
                    continue
                one = {"design": name, "size": size, "rep": rep, "config": config}
                folders = Folders(built, f"{name}-{size}-{rep}-{config}")
                drop_others(built, folders)
                if not results.done(one | {"phase": "use"}):
                    extra = {"made_up": size > real, "real_docs": min(size, real), "run": settings,
                             "versions": versions()}
                    try:
                        measure(name, size, folders, docs, args, one, results, extra, skipped)
                    except Stopped as error:        # this one outgrew a limit; the next may not
                        results.not_fit(one | {"phase": "use"}, str(error))
                        too_big.add((name, size))
                        folders.drop()
                        print(f"  did not fit: {error}")
                if results.done(one | {"phase": "use"}) and not args.keep:
                    folders.drop()
    for name, reason in skipped.items():
        print(f"skipped {name}: {reason}")


def measure(name, size, folders, docs, args, one, results, extra, skipped) -> None:
    """Load, unless a clean copy of a load is there, then measure the design."""
    cache, per_doc = args.cache, measured_per_doc(results, name)

    def refuse(phase: str, built_bytes: int = 0) -> None:
        if reason := why_not(name, size, phase, cache, built_bytes, per_doc):
            raise Stopped(reason)

    if folders.clean_ok.exists() and not folders.built_ok.exists():
        folders.restore()       # a measurement was stopped: it changed the index, so start from the copy
    if not (results.done(one | {"phase": "load"}) and folders.built_ok.exists()):
        refuse("load")
        folders.make()
        if not step(name, "load", size, folders.work, docs, args, one | {"phase": "load"}, results, extra,
                    skipped):
            return
        folders.built_ok.touch()
    size_built = limits.folder_bytes(folders.work)
    if not folders.clean_ok.exists():
        if why_not(name, size, "copy", cache, size_built):
            print("  no room for a clean copy: a stop now means loading again")
        else:
            folders.keep_clean()
    refuse("use", size_built)
    folders.built_ok.unlink()       # measuring changes the index
    step(name, "use", size, folders.work, docs, args, one | {"phase": "use"}, results, {})


def step(name, phase, size, folder, docs, args, key, results, extra, skipped=None) -> bool:
    command = [sys.executable, str(HERE / "worker.py"), phase, name, "--folder", str(folder), "--docs",
               str(docs), "--size", str(size), "--containers", str(args.containers), "--seed",
               str(args.seed), "--threads", str(args.threads)]
    if args.max_chars:
        command += ["--max-chars", str(args.max_chars)]
    before = {"type": "machine", **machine(args.cache)}
    print(f"{name} {size} rep {key['rep']} {phase} ...", end=" ", flush=True)
    began = time.monotonic()
    code, records, error = work(command, args.cache)
    print(f"{time.monotonic() - began:.0f} s", flush=True)
    if code == 3 and skipped is not None:
        skipped[name] = records[-1]["reason"] if records else "skipped"
        print(f"  skipped: {skipped[name]}")
        return False
    if code:
        results.fail(key, scrub(error))
        print(f"  FAILED: {scrub(error)}")
        return False
    records.insert(0, before)
    if phase == "load":
        records.append({"type": "disk", "bytes": limits.folder_bytes(folder)})
        records[1].update(extra)
    results.add(key, records)
    return True


def main() -> None:
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=raw)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1_000, SMALL])
    parser.add_argument("--designs", nargs="+", default=list(DESIGNS), choices=list(DESIGNS))
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--containers", type=int, default=1000)
    parser.add_argument("--max-chars", type=int, help="cut every document to this many characters")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--threads", type=int, default=4,
                        help="processor cores measured with, and of the machine priced on")
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--cache", type=Path, default=limits.CACHE)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--keep", action="store_true", help="keep the built designs on disk")
    parser.add_argument("--allow-large", action="store_true", help=f"allow sizes above {SMALL:,}")
    args = parser.parse_args()
    if max(args.sizes) > SMALL and not args.allow_large:
        parser.error(f"sizes above {SMALL:,} need --allow-large: they take hours and much memory and disk")
    try:
        run(args)
    except Stopped as error:
        sys.exit(f"stopped: {error}. Run again to resume.")


if __name__ == "__main__":
    main()
