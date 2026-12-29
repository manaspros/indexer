"""Measure every design at every size, one process at a time, resuming where an earlier run stopped.

    python experiments/scaling/run.py                      1k and 10k documents, 3 repetitions
    python experiments/scaling/run.py --sizes 100000 500000 --allow-large --reps 1
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import cores
import limits
import psutil
from corpus import SOURCE, prepare
from designs import DESIGNS
from results import Results

HERE = Path(__file__).parent
RESULTS = HERE / "results" / "results.jsonl"
SMALL = 10_000
# Bytes a built design took per document at 10,000 documents, until a larger size has been measured.
DISK_PER_DOC = {"sqlite": 28_000, "duckdb-sql": 10_000, "duckdb-fts": 5_000, "ducklake": 8_000,
                "lancedb": 9_000}
INDEX_ONLY_PER_DOC = {"sqlite": 21_000}     # designs that store more than passages: just those and the index
LEFT_OUT = {"duckdb-fts": 500_000}          # not run from this size: it fails an access check already
PAUSE, TRIES = 60.0, 30                     # waiting for other programs to free memory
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
    found = {"python": platform.python_version()}
    for name in ("duckdb", "lancedb", "pylance", "pyarrow", "numpy", "psutil"):
        try:
            found[name] = version(name)
        except PackageNotFoundError:
            found[name] = None
    return found


def product_commit() -> str:
    """The last commit that changed the product's source, and a mark of any change not yet committed."""
    def git(*words: str) -> str:
        return subprocess.run(["git", "-C", str(HERE.parent.parent), *words], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", check=True).stdout
    commit = git("log", "-1", "--format=%H", "--", "src").strip()
    changed = git("diff", "HEAD", "--", "src")
    return commit + ("+" + hashlib.sha1(changed.encode()).hexdigest()[:8] if changed else "")


def resume_key(args) -> tuple[dict, str]:
    """What a finished step depends on, and the short name of it that resuming goes by."""
    settings = {"containers": args.containers, "max_chars": args.max_chars, "seed": args.seed,
                "threads": args.threads, "cores": args.cores, "harness": 4, "product": product_commit(),
                "versions": versions()}
    return settings, hashlib.sha1(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:8]


class Stopped(RuntimeError):
    """The design itself would cross, or crossed, a limit."""


class Crowded(RuntimeError):
    """Other programs hold the memory: nothing to say about the design."""


def own_fault(free_before: int, used: int) -> bool:
    """With the other programs as they were when the step began, would the design alone have crossed?"""
    return free_before - used < limits.LEAST_MEMORY


def kill_tree(child: subprocess.Popen) -> None:
    """The process and all it started: on Windows a venv's python is only the parent of the real one."""
    try:
        family = psutil.Process(child.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        family = []
    child.kill()
    for each in family:
        try:
            each.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(family, timeout=30)
    child.wait()


def tree_bytes(pid: int) -> int:
    total = 0
    try:
        root = psutil.Process(pid)
        for each in [root, *root.children(recursive=True)]:
            total += each.memory_info().rss
    except psutil.NoSuchProcess:
        pass
    return total


def largest_others() -> str:
    """For the console only: the names of what else runs do not belong in committed results."""
    held: dict[str, int] = {}
    for each in psutil.process_iter(["name", "memory_info"]):
        if each.info["memory_info"]:
            held[each.info["name"]] = held.get(each.info["name"], 0) + each.info["memory_info"].rss
    return ", ".join(f"{n} {b / 2**30:.1f} GB" for n, b in sorted(held.items(), key=lambda x: -x[1])[:4])


def work(command: list[str], cache: Path) -> tuple[int, list[dict], str]:
    """Run one worker, watching the limits. Its exit code, records and last error line."""
    with tempfile.TemporaryFile("w+", encoding="utf-8") as out, \
            tempfile.TemporaryFile("w+", encoding="utf-8") as errors:
        free_before, used = psutil.virtual_memory().available, 0
        child = subprocess.Popen([*command, "--runner", str(os.getpid())], stdout=out, stderr=errors)
        looked, walked, busy = time.monotonic(), 0.0, []
        psutil.cpu_percent()
        try:
            while child.poll() is None:
                time.sleep(1)
                used = max(used, tree_bytes(child.pid))
                walk = time.monotonic() - walked > 30
                if walk:
                    walked = time.monotonic()
                crossed = limits.check(cache, walk=walk)
                if crossed:
                    held = f"{crossed}; this design held {used / 2**30:.1f} GB"
                    if psutil.virtual_memory().available < limits.LEAST_MEMORY \
                            and not own_fault(free_before, used):
                        print(f"  largest programs now: {largest_others()}")
                        raise Crowded(f"{held}, so other programs took the rest")
                    raise Stopped(held)
                if time.monotonic() - looked > 5:
                    looked = time.monotonic()
                    busy.append(psutil.cpu_percent())
        finally:
            if child.poll() is None:
                kill_tree(child)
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
    table = INDEX_ONLY_PER_DOC if phase == "index_only" else DISK_PER_DOC
    disk, memory = limits.expected(size, per_doc or table.get(name, 32_000), MEMORY_CAP.get(name, 4e9))
    if phase == "copy":
        return built_bytes, 0
    if phase == "use" and built_bytes:
        disk = built_bytes // 2        # upkeep and writes
    return disk, memory


def why_not(name: str, size: int, phase: str, cache: Path, built_bytes: int = 0,
            per_doc: float | None = None) -> Stopped | Crowded | None:
    disk, memory = need(name, size, phase, built_bytes, per_doc)
    there = limits.folder_bytes(cache), shutil.disk_usage(cache).free
    machine = psutil.virtual_memory()
    reason = limits.does_not_fit(disk, memory, *there, machine.available)
    if not reason:
        return None
    # Only memory is short, and the machine could hold the step: the others are in the way.
    disk_fits = not limits.does_not_fit(disk, 0, *there, machine.total)
    if disk_fits and machine.total - memory >= limits.LEAST_MEMORY:
        print(f"  largest programs now: {largest_others()}")
        return Crowded(f"{reason}; other programs hold the memory")
    return Stopped(reason)


def measured_per_doc(results: Results, name: str, kind: str = "disk") -> float | None:
    """Bytes per document on disk at the largest size this design was built at."""
    sizes = {r["size"]: r["bytes"] / r["size"] for r in results.finished()
             if r["design"] == name and r["type"] == kind and r["size"]}
    return sizes[max(sizes)] if sizes else None


def remove_tree(folder: Path, attempts: int = 20, pause: float = 0.5) -> None:
    """Delete, waiting a little where Windows still holds the files of a process that was just killed."""
    for attempt in range(attempts):
        try:
            shutil.rmtree(folder)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(pause)


class Folders:
    """A design's data: the folder it runs in, a clean copy of it as loaded, and the index alone.

    Every folder made here gets a note beside it, and only noted folders are ever deleted.
    """

    def __init__(self, built: Path, name: str) -> None:
        self.work = built / name
        self.clean, self.alone = built / f"{name}-clean", built / f"{name}-index-only"
        self.built_ok, self.clean_ok = built / f"{name}.built", built / f"{name}-clean.ok"

    def make(self, folder: Path | None = None) -> None:
        folder = folder or self.work
        self.drop(folder)
        folder.parent.mkdir(parents=True, exist_ok=True)
        note(folder)
        folder.mkdir()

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
        for each in [folder] if folder else [self.work, self.clean, self.alone]:
            if each == self.work:
                self.built_ok.unlink(missing_ok=True)
            elif each == self.clean:
                self.clean_ok.unlink(missing_ok=True)
            drop(each)


def note(folder: Path) -> None:
    folder.with_name(folder.name + ".ours").touch()


def drop(folder: Path) -> None:
    mark = folder.with_name(folder.name + ".ours")
    if mark.exists():
        remove_tree(folder)
        mark.unlink()


def drop_others(built: Path, keep: Folders) -> None:
    """One design's data on disk at a time: delete what this program made for any other."""
    for mark in built.glob("*.ours"):
        folder = mark.with_suffix("")
        if folder not in (keep.work, keep.clean, keep.alone):
            drop(folder)
            for flag in (".built", ".ok"):
                folder.with_name(folder.name + flag).unlink(missing_ok=True)


# --- the run ----------------------------------------------------------------------------------------


def patiently(task, postponed):
    """Run task, waiting and running it again while other programs hold the memory."""
    for attempt in range(TRIES):
        try:
            return task()
        except Crowded as error:
            print(f"  waiting: {error}")
            if attempt == TRIES - 1:
                postponed(str(error))
                raise
            time.sleep(PAUSE)


def finished(results: Results, name: str, one: dict) -> bool:
    phases = ["use", "index_only"] if name in INDEX_ONLY_PER_DOC else ["use"]
    return all(results.done(one | {"phase": phase}) for phase in phases)


def run(args) -> None:
    results, cache = Results(args.results), args.cache
    cache.mkdir(parents=True, exist_ok=True)
    if (crossed := limits.check(cache)) and "memory" not in crossed:     # memory is waited for, per step
        raise Stopped(crossed)
    args.cores = args.cores or cores.choose(cache, args.threads)
    if len(args.cores) != args.threads:
        raise Stopped(f"--cores names {len(args.cores)} cores, --threads {args.threads}")
    settings, config = resume_key(args)
    print(f"cores {args.cores}, product {settings['product'][:12]}, settings {config}")
    skipped: dict[str, str] = {}
    built = cache / "built"
    for name in args.designs:       # once, on made-up text: when deleted words leave the files
        key = {"design": name, "size": 0, "rep": 0, "phase": "purge", "config": config}
        folders = Folders(built, f"{name}-purge-{config}")
        if not results.done(key):
            def purge(name=name, folders=folders, key=key):
                folders.make()
                step(name, "purge", 0, folders.work, SOURCE, args, key, results, {}, skipped)
            patiently(purge, lambda reason, key=key: results.postpone(key, reason))
            folders.drop()
    too_big: set[tuple[str, int]] = set()
    for size in args.sizes:
        docs, real = prepare(size, cache / "corpus", args.source)
        for rep in range(args.reps):
            for name in args.designs:
                if name in skipped or (name, size) in too_big:
                    continue
                if size >= LEFT_OUT.get(name, float("inf")):
                    print(f"{name} {size}: left out, it fails an access check already")
                    continue
                one = {"design": name, "size": size, "rep": rep, "config": config}
                folders = Folders(built, f"{name}-{size}-{rep}-{config}")
                drop_others(built, folders)
                if not finished(results, name, one):
                    extra = {"made_up": size > real, "real_docs": min(size, real), "run": settings}
                    try:
                        task = partial(measure, name, size, folders, docs, args, one, results, extra, skipped)
                        patiently(task,
                                  lambda reason, one=one: results.postpone(one | {"phase": "use"}, reason))
                    except Stopped as error:        # this one outgrew a limit; the next may not
                        results.not_fit(one | {"phase": "use"}, str(error))
                        too_big.add((name, size))
                        folders.drop()
                        print(f"  did not fit: {error}")
                if finished(results, name, one) and not args.keep:
                    folders.drop()
    for name, reason in skipped.items():
        print(f"skipped {name}: {reason}")


def measure(name, size, folders, docs, args, one, results, extra, skipped) -> None:
    """Load, unless a clean copy of a load is there, then measure the design, then its index alone."""
    cache, per_doc = args.cache, measured_per_doc(results, name)
    alone = name in INDEX_ONLY_PER_DOC
    alone_per_doc = measured_per_doc(results, name, "index_only")

    def refuse(phase: str, built_bytes: int = 0) -> None:
        each = alone_per_doc if phase == "index_only" else per_doc
        if reason := why_not(name, size, phase, cache, built_bytes, each):
            raise reason

    if not results.done(one | {"phase": "use"}):
        if folders.clean_ok.exists() and not folders.built_ok.exists():
            folders.restore()   # a measurement was stopped: it changed the index, so start from the copy
        if not (results.done(one | {"phase": "load"}) and folders.built_ok.exists()):
            refuse("load")
            if alone:           # built after the whole store is gone, but no use loading if it can't be
                refuse("index_only")
            folders.make()
            if not step(name, "load", size, folders.work, docs, args, one | {"phase": "load"}, results,
                        extra, skipped):
                return
            folders.built_ok.touch()
        size_built = limits.folder_bytes(folders.work)
        if not folders.clean_ok.exists():
            if isinstance(why_not(name, size, "copy", cache, size_built), Stopped):
                print("  no room for a clean copy: a stop now means loading again")
            else:
                folders.keep_clean()
        refuse("use", size_built)
        folders.built_ok.unlink()       # measuring changes the index
        if not step(name, "use", size, folders.work, docs, args, one | {"phase": "use"}, results, {}):
            return
    if alone:
        if not args.keep:
            folders.drop(folders.work)
            folders.drop(folders.clean)
        refuse("index_only")
        folders.make(folders.alone)
        step(name, "index_only", size, folders.alone, docs, args, one | {"phase": "index_only"}, results,
             {})


def step(name, phase, size, folder, docs, args, key, results, extra, skipped=None) -> bool:
    command = [sys.executable, str(HERE / "worker.py"), phase, name, "--folder", str(folder), "--docs",
               str(docs), "--size", str(size), "--containers", str(args.containers), "--seed",
               str(args.seed), "--cores", ",".join(map(str, args.cores))]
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
    parser.add_argument("--cores", type=int, nargs="+",
                        help="logical processors to measure on; without, the fastest by a short probe")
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
    except (Stopped, Crowded) as error:
        sys.exit(f"stopped: {error}. Run again to resume; clean copies of builds are kept.")


if __name__ == "__main__":
    main()
