"""One phase of one repetition of one design, in its own process. run.py starts it and keeps what it prints.

load: build the design from the documents, then grant the readers.
use:  a cold start, warm searches as loaded and again after upkeep, reads, updates, access removal,
      searches after many small writes, and last the access checks.

index_only: for a design that stores more than passages, build just the passages and index, to compare.

The process is held to the processor cores given by --cores, and stops by itself if the runner that
started it is gone.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
from base import Doc, Missing, NotBuilt, passages
from checks import run_access
from corpus import container_of, documents, queries
from designs import design_class, open_design, settings
from limits import folder_bytes
from residue import probe

SHARES = (0.001, 0.1, 1.0)
READERS_PER_SHARE = 4
AT_ONCE = (1, 8, 20)
LIMIT = 20
WARMUP, CELL_SECONDS = 5, 45.0
TOTAL = {1: 200, 8: 400, 20: 600}      # searches timed, by how many run at once
BLOCKS = 5                              # parts of a cell whose 95th percentiles show its spread
ORPHANED = 4                            # the exit code of a worker whose runner is gone
SAMPLES, SAMPLE_SECONDS = 10, 30.0
PROCESS = psutil.Process()


def emit(**record) -> None:
    print(json.dumps(record), flush=True)


def readers(containers: int, seed: int) -> dict[str, list[int]]:
    """Several readers per share, each with its own random containers; one reads everything."""
    rng, found = random.Random(seed), {}
    for share in SHARES:
        size = max(1, round(share * containers))
        for i in range(1 if size == containers else READERS_PER_SHARE):
            found[f"r{share:g}-{i}".replace(".", "_")] = sorted(rng.sample(range(containers), size))
    return found


def names(all_readers: dict, share: float) -> list[str]:
    prefix = f"r{share:g}-".replace(".", "_")
    return [r for r in all_readers if r.startswith(prefix)]


def peak_bytes() -> int:
    memory = PROCESS.memory_info()
    return getattr(memory, "peak_wset", None) or memory.rss


def cpu_seconds() -> float:
    times = PROCESS.cpu_times()
    return times.user + times.system


def spread_ms(seconds: list[float]) -> dict:
    ordered = sorted(seconds)

    def at(p: float) -> float:
        place = p * (len(ordered) - 1)
        low = int(place)
        high = min(low + 1, len(ordered) - 1)
        return 1000 * (ordered[low] + (ordered[high] - ordered[low]) * (place - low))
    return {"p50_ms": round(at(0.5), 3), "p95_ms": round(at(0.95), 3), "samples": len(ordered)}


def limit_cores(cores: list[int]) -> None:
    """Hold the process and the libraries' pools to these cores. Before any design is imported."""
    os.environ["SCALING_THREADS"] = os.environ["LANCE_CPU_THREADS"] = str(len(cores))
    os.environ["LANCE_MEM_POOL_SIZE"] = str(4 * 2**30)
    PROCESS.cpu_affinity(cores)


def stop_with(runner: int) -> None:
    """End this process when the runner's ends: nothing else watches the limits, or wants the result."""
    try:
        watched = psutil.Process(runner)
    except psutil.NoSuchProcess:
        os._exit(ORPHANED)

    def watch() -> None:
        while watched.is_running():
            time.sleep(1)
        os._exit(ORPHANED)
    threading.Thread(target=watch, daemon=True).start()


class Documents:
    """The documents of a size, batch by batch, with the time spent making them kept apart."""

    def __init__(self, args) -> None:
        self.args = args
        self.wall = self.cpu = 0.0
        self.docs = self.chars = self.passages = 0

    def __iter__(self):
        args = self.args
        source = documents(args.docs, args.size, args.containers, args.max_chars)
        while True:
            wall, cpu = time.perf_counter(), cpu_seconds()
            batch = next(source, None)
            self.passages += sum(len(passages(d)) for d in batch or ())     # outside the timing
            self.wall += time.perf_counter() - wall
            self.cpu += cpu_seconds() - cpu
            if batch is None:
                return
            self.docs += len(batch)
            self.chars += sum(len(d.title) + len(d.body) for d in batch)
            yield batch


def timed_load(build, args) -> tuple[object, Documents, dict]:
    """What build(batches) returns, and the seconds it took without the making of documents."""
    made = Documents(args)
    wall, cpu = time.perf_counter(), cpu_seconds()
    built = build(made)
    return built, made, {"seconds": round(time.perf_counter() - wall - made.wall, 3),
                         "cpu_seconds": round(cpu_seconds() - cpu - made.cpu, 3)}


def load(args) -> None:
    design = open_design(args.design, args.folder)
    _, made, took = timed_load(design.load, args)
    emit(type="load", **took, docs=made.docs, text_chars=made.chars, passages=made.passages,
         peak_bytes=peak_bytes(), settings=settings(args.design), threads=len(args.cores),
         cores=args.cores)
    for reader, containers in readers(args.containers, args.seed).items():
        design.grant(reader, containers)
    design.grant("revoked", range(args.containers))
    design.close()


def index_only(args) -> None:
    build = design_class(args.design).load_index_only
    size, _, took = timed_load(lambda batches: build(args.folder, batches), args)
    emit(type="index_only", **took, bytes=size)


def timed_search(design, reader: str, query: str) -> tuple[float, list]:
    """What a request costs: working out what the reader may open, then searching it."""
    began = time.perf_counter()
    hits = design.search(query, design.readable(reader), LIMIT)
    return time.perf_counter() - began, hits


def cell(design, chosen: list[str], words: list[str], at_once: int) -> dict:
    """Search times with `at_once` searches running all the time.

    They start together. Each thread begins another search as soon as one ends, also after the last timed
    one has begun, so that no timed search finishes beside idle threads.
    """
    for i in range(WARMUP):
        timed_search(design, chosen[i % len(chosen)], words[-1 - i])
    total, least = TOTAL.get(at_once, 30 * at_once), 5 * at_once
    lock, together = threading.Lock(), threading.Barrier(at_once)
    found: list[tuple[int, float, int]] = []    # (order begun, seconds, hits)
    sent = timed = running = 0                  # searches begun, begun and timed, timed and unfinished
    broken = False
    stop = time.perf_counter() + CELL_SECONDS

    def person() -> None:
        nonlocal sent, timed, running, broken
        together.wait()
        while True:
            with lock:
                more = timed < total and (time.perf_counter() < stop or timed < least)
                if broken or not (more or running):
                    return
                number, sent = sent, sent + 1
                order = timed if more else None
                if more:
                    timed, running = timed + 1, running + 1
            try:
                took, hits = timed_search(design, chosen[number % len(chosen)], words[number % len(words)])
            except BaseException:
                broken = True
                raise
            if order is not None:
                with lock:
                    found.append((order, took, len(hits)))
                    running -= 1

    cpu, wall = cpu_seconds(), time.perf_counter()
    if at_once == 1:
        person()
    else:
        with ThreadPoolExecutor(at_once) as pool:
            for each in [pool.submit(person) for _ in range(at_once)]:
                each.result()
    wall, cpu = time.perf_counter() - wall, cpu_seconds() - cpu
    seconds = [took for _, took, _ in sorted(found)]
    whole = spread_ms(seconds)
    size = max(1, len(seconds) // BLOCKS)
    blocks = [spread_ms(seconds[i:i + size])["p95_ms"] for i in range(0, size * BLOCKS, size)
              if seconds[i:i + size]]
    return whole | {
        "p95_low_ms": min(*blocks, whole["p95_ms"]), "p95_high_ms": max(*blocks, whole["p95_ms"]),
        "max_ms": round(1000 * max(seconds), 3), "cpu_ms": round(1000 * cpu / sent, 3),
        "per_second": round(sent / wall, 2),
        "mean_hits": round(sum(h for *_, h in found) / len(found), 2)}


def marker(i: int) -> str:
    """A word no document holds: letters only, as some tokenisers drop digits."""
    return "zzmark" + "".join("abcdefghij"[int(d)] for d in str(i)) + "zz"


def sampled(step) -> tuple[list[float], float]:
    """Run step(i) up to SAMPLES times within SAMPLE_SECONDS. Its seconds, and processor seconds each."""
    took, cpu, stop = [], cpu_seconds(), time.perf_counter() + SAMPLE_SECONDS
    for i in range(SAMPLES):
        took.append(step(i))
        if time.perf_counter() > stop:
            break
    return took, (cpu_seconds() - cpu) / len(took)


def use(args) -> None:
    all_readers = readers(args.containers, args.seed)
    made = queries(args.docs, args.containers, seed=args.seed)
    words = [q for q, _ in made]
    everything = names(all_readers, 1.0)[0]

    began = time.perf_counter()
    design = open_design(args.design, args.folder)
    opened = time.perf_counter()
    timed_search(design, everything, words[0])
    emit(type="cold", open_ms=round(1000 * (opened - began), 1),
         first_search_ms=round(1000 * (time.perf_counter() - opened), 1),
         note="new process; the operating system's file cache was not emptied")

    def searches(state: str) -> None:
        for share in SHARES:
            for at_once in AT_ONCE:
                emit(type="search", state=state, share=share, at_once=at_once,
                     **cell(design, names(all_readers, share), words, at_once))

    searches("as loaded")
    size_before, cpu, wall = folder_bytes(args.folder), cpu_seconds(), time.perf_counter()
    design.settle()
    emit(type="upkeep", seconds=round(time.perf_counter() - wall, 3),
         cpu_seconds=round(cpu_seconds() - cpu, 3), disk_before_bytes=size_before,
         disk_after_bytes=folder_bytes(args.folder))
    searches("after upkeep")

    pool = [hit.passage for q in words[:40] for hit in timed_search(design, everything, q)[1]]
    pool = list(dict.fromkeys(pool))
    rng, readable, took, chars = random.Random(args.seed), design.readable(everything), [], 0
    for _ in range(30):
        chosen = rng.sample(pool, min(20, len(pool)))
        began = time.perf_counter()
        texts = design.read(chosen, readable)
        took.append(time.perf_counter() - began)
        chars += sum(map(len, texts.values()))
    emit(type="read", passages=min(20, len(pool)), chars=round(chars / len(took)), **spread_ms(took))
    emit(type="memory", search_peak_bytes=peak_bytes(), search_rss_bytes=PROCESS.memory_info().rss)

    originals = next(documents(args.docs, args.size, args.containers, args.max_chars, batch=40))

    def updated(i: int) -> float:
        doc, word = originals[i], marker(i)
        began = time.perf_counter()
        design.update([Doc(doc.id, doc.container, doc.title, f"{word}\n{doc.body}")])
        while not any(h.item == f"erb:{doc.id}" for h in design.search(word, readable, LIMIT)):
            if time.perf_counter() - began > 60:
                raise RuntimeError("an update did not show in search within 60 s")
        return time.perf_counter() - began
    took, cpu = sampled(updated)
    emit(type="update", cpu_ms=round(1000 * cpu, 3), **spread_ms(took))

    def removed(i: int) -> float:
        item, word = f"erb:{originals[i].id}", marker(i)
        began = time.perf_counter()
        design.remove(item)
        if any(h.item == item for h in design.search(word, readable, LIMIT)):
            raise RuntimeError("a removed item still shows")
        return time.perf_counter() - began
    emit(type="remove", **spread_ms(sampled(removed)[0]))

    probe: list[tuple[str, int]] = []
    for q in words:
        hits = design.search(q, readable, 1)
        if hits:
            container = container_of(hits[0].item, args.containers)
            if container not in {c for _, c in probe}:
                probe.append((q, container))
        if len(probe) == SAMPLES:
            break
    still_shown, removed_containers = [], set()

    def revoked(i: int) -> float:
        query, container = probe[i % len(probe)]
        began = time.perf_counter()
        design.revoke("revoked", container)
        hits = design.search(query, design.readable("revoked"), LIMIT)
        took = time.perf_counter() - began
        removed_containers.add(container)
        still_shown.append(sum(container_of(h.item, args.containers) == container for h in hits))
        return took
    took, _ = sampled(revoked)
    emit(type="revoke", still_shown=sum(still_shown), **spread_ms(took))

    small_writes(design, args, everything, words)
    check(design, args, all_readers, made, removed_containers)
    design.close()


def small_writes(design, args, everything: str, words: list[str]) -> None:
    """Search time and size after many small writes, and after upkeep has dealt with them."""
    wanted, written = min(max(20, args.size // 20), 500), 0
    stop = time.perf_counter() + CELL_SECONDS
    for batch in documents(args.docs, args.size, args.containers, args.max_chars, batch=10):
        design.update(batch)
        written += len(batch)
        if written >= wanted or time.perf_counter() > stop:
            break
    before = cell(design, [everything], words, 1)
    size_before = folder_bytes(args.folder)
    began = time.perf_counter()
    design.settle()
    seconds = time.perf_counter() - began
    after = cell(design, [everything], words, 1)
    emit(type="small_writes", documents_rewritten=written, upkeep_seconds=round(seconds, 3),
         before_p50_ms=before["p50_ms"], before_p95_ms=before["p95_ms"], after_p50_ms=after["p50_ms"],
         after_p95_ms=after["p95_ms"], disk_before_bytes=size_before,
         disk_after_bytes=folder_bytes(args.folder))


def purge(args) -> None:
    for record in probe(args.design, args.folder):
        emit(**record)


def check(design, args, all_readers: dict, made: list[tuple[str, int]], removed: set[int]) -> None:
    def where(item: str) -> int:
        return container_of(item, args.containers)

    everything = set(range(args.containers))
    chosen = [r for share in SHARES for r in names(all_readers, share)[:2]]
    truth = {r: set(all_readers[r]) for r in chosen} | {"revoked": everything - removed,
                                                        "leaver": everything}
    design.grant("leaver", sorted(everything))
    words = [q for q, _ in made]

    # A tenth of the containers, and queries taken from what this reader can open, so that there is an
    # order to disturb.
    reader = names(all_readers, 0.1)[0]
    allowed = truth[reader]
    mine = [q for q, c in made if c in allowed and len(design.search(q, allowed, 10)) >= 3][:25]
    closed = sorted(everything - allowed)
    rng = random.Random(args.seed + 1)
    count = min(max(100, args.size // 10), 2000)
    hidden = []
    for i in range(count):
        # One word of one query, many times: it makes that word common, but only where the reader can't look.
        word = rng.choice(mine[i % len(mine)].split()) if mine else "nothing"
        hidden.append(Doc(f"hidden-{i}", closed[i % len(closed)], "added", " ".join([word] * 8)))
    probes = []
    for q in words[:40]:
        for hit in design.search(q, everything, 1):
            if where(hit.item) not in {c for _, c in probes} and len(probes) < 5:
                probes.append((q, where(hit.item)))
    for record in run_access(design, truth, queries=words[:40], reader=reader, mine=mine, hidden=hidden,
                             leaver="leaver", probes=probes, container_of=where,
                             containers=args.containers):
        emit(type="check", **record)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["load", "use", "purge", "index_only"])
    parser.add_argument("design")
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--docs", type=Path, required=True)
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--containers", type=int, required=True)
    parser.add_argument("--max-chars", type=int)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--cores", type=lambda text: [int(c) for c in text.split(",")], required=True)
    parser.add_argument("--runner", type=int, help="the process to stop with")
    args = parser.parse_args()
    if args.runner:
        stop_with(args.runner)
    limit_cores(args.cores)
    try:
        {"load": load, "use": use, "purge": purge, "index_only": index_only}[args.phase](args)
    except (Missing, NotBuilt) as error:
        emit(type="skipped", reason=str(error))
        sys.exit(3)


if __name__ == "__main__":
    main()
