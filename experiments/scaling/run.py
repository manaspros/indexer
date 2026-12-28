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


def run(args) -> None:
    results, cache = Results(args.results), args.cache
    if crossed := limits.check(cache):
        raise Stopped(crossed)
    settings = {"containers": args.containers, "max_chars": args.max_chars, "seed": args.seed, "harness": 2}
    config = hashlib.sha1(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:8]
    skipped: dict[str, str] = {}
    for name in args.designs:       # once, on made-up text: when deleted words leave the files
        key = {"design": name, "size": 0, "rep": 0, "phase": "purge", "config": config}
        folder = cache / "built" / f"{name}-purge-{config}"
        if not results.done(key):
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            step(name, "purge", 0, folder, SOURCE, args, key, results, {}, skipped)
            shutil.rmtree(folder, ignore_errors=True)
    for size in args.sizes:
        docs, real = prepare(size, cache / "corpus", args.source)
        for rep in range(args.reps):
            for name in args.designs:
                if name in skipped:
                    continue
                folder = cache / "built" / f"{name}-{size}-{rep}-{config}"
                built = folder / "built.ok"
                for phase in ("load", "use"):
                    key = {"design": name, "size": size, "rep": rep, "phase": phase, "config": config}
                    if results.done(key):
                        continue
                    if phase == "use" and not built.exists():
                        # Measuring changes an index, so a stopped measurement needs a fresh build.
                        if not build(name, size, rep, folder, docs, args, key | {"phase": "load"}, results,
                                     real, settings):
                            break
                    if phase == "load":
                        if not build(name, size, rep, folder, docs, args, key, results, real, settings,
                                     skipped):
                            break
                        continue
                    built.unlink()
                    step(name, "use", size, folder, docs, args, key, results, {})
                if not args.keep and results.done({"design": name, "size": size, "rep": rep, "phase": "use",
                                                   "config": config}):
                    shutil.rmtree(folder, ignore_errors=True)
    for name, reason in skipped.items():
        print(f"skipped {name}: {reason}")


def build(name, size, rep, folder, docs, args, key, results, real, settings, skipped=None) -> bool:
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    extra = {"made_up": size > real, "real_docs": min(size, real), "run": settings, "versions": versions()}
    ok = step(name, "load", size, folder, docs, args, key, results, extra, skipped)
    if ok:
        (folder / "built.ok").touch()
    return ok


def step(name, phase, size, folder, docs, args, key, results, extra, skipped=None) -> bool:
    command = [sys.executable, str(HERE / "worker.py"), phase, name, "--folder", str(folder), "--docs",
               str(docs), "--size", str(size), "--containers", str(args.containers), "--seed", str(args.seed)]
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
        shutil.rmtree(folder, ignore_errors=True)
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
