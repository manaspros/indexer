"""Run with the experiment's environment: python -m pytest experiments/scaling"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import cores
import limits
import psutil
import pytest
import run
import worker
from base import Doc, Hit, Missing
from charts import Panel, write_chart
from checks import run_access
from cost import monthly
from designs import open_design
from report import crossings, extend, latest, points, same_price, summarise, verdict
from residue import holding
from results import Results

# --- access checks ------------------------------------------------------------------------------


class Memory:
    """A correct design in memory. `recent` holds what was written since the last upkeep."""

    def __init__(self):
        self.docs, self.grants, self.recent = {}, {}, set()

    def grant(self, reader, containers):
        self.grants[reader] = self.grants.get(reader, set()) | set(containers)

    def revoke(self, reader, container):
        self.grants[reader].discard(container)

    def readable(self, reader):
        return frozenset(self.grants.get(reader, ()))

    def update(self, docs):
        self.docs.update({d.id: d for d in docs})
        self.recent |= {d.id for d in docs}

    def settle(self):
        self.recent = set()

    def visible(self, doc, containers):
        return doc.container in containers

    def shared_statistics(self):
        return False

    def search(self, query, containers, limit):
        seen = [d for d in self.docs.values() if self.visible(d, containers)]
        counted = self.docs.values() if self.shared_statistics() else seen
        df = {t: sum(t in d.body.split() for d in counted) for t in query.split()}
        scored = [(sum(d.body.split().count(t) / (1 + df[t]) for t in df), d.id) for d in seen]
        return [Hit(i, i, s) for s, i in sorted(scored, key=lambda x: (-x[0], x[1])) if s][:limit]

    def read(self, ids, containers):
        return {i: self.docs[i].body for i in ids if self.visible(self.docs[i], containers)}


class Leaks(Memory):
    def visible(self, doc, containers):
        return True


class SharedStatistics(Memory):
    def shared_statistics(self):
        return True


# The four mistakes an independent check planted, which the first version of the checks let through.
class LeaksRecentWrites(Memory):
    def visible(self, doc, containers):
        return doc.container in containers or doc.id in self.recent


class ReorderedUntilUpkeep(Memory):
    def shared_statistics(self):
        return bool(self.recent)


class RevokeDoesNothing(Memory):
    def revoke(self, reader, container):
        pass


class ReadsMoreThanGranted(Memory):
    def readable(self, reader):
        return super().readable(reader) | {2}


CONTAINERS = 3
CONTAINER_OF = {"a": 0, "b": 0, "c": 1, "d": 2}      # the added documents say themselves where they are
HIDDEN = [Doc(f"h{i}", 1, "", "apple " * 3) for i in range(20)]


def checked(kind):
    """Run the checks as the harness does, and say which failed."""
    design = kind()
    design.update([Doc("a", 0, "", "apple apple pear"), Doc("b", 0, "", "pear pear pear"),
                   Doc("c", 1, "", "apple pear secret"), Doc("d", 2, "", "plum")])
    truth = {"r": {0}, "insider": {1}, "leaver": {0, 1}}     # insider may see what is added
    for reader, containers in truth.items():
        design.grant(reader, containers)
    records = run_access(design, truth, queries=["apple pear"], reader="r", mine=["apple pear"],
                         hidden=HIDDEN, leaver="leaver", probes=[("secret", 1)],
                         container_of=CONTAINER_OF.get, containers=CONTAINERS)
    return {r["check"]: r["passed"] for r in records}


def test_a_correct_design_passes_every_check():
    assert checked(Memory) == {"no_forbidden": True, "order_unchanged": True, "revoke": True}


@pytest.mark.parametrize("kind, fails", [
    (Leaks, "no_forbidden"), (SharedStatistics, "order_unchanged"), (LeaksRecentWrites, "no_forbidden"),
    (ReorderedUntilUpkeep, "order_unchanged"), (RevokeDoesNothing, "revoke"),
    (ReadsMoreThanGranted, "no_forbidden")])
def test_a_planted_mistake_is_caught(kind, fails):
    assert checked(kind)[fails] is False


def test_a_check_that_saw_nothing_proves_nothing():
    design = Memory()
    records = run_access(design, {"r": {0}, "leaver": {0}}, queries=["zzz"], reader="r", mine=["zzz"],
                         hidden=HIDDEN, leaver="leaver", probes=[], container_of=CONTAINER_OF.get,
                         containers=CONTAINERS)
    assert [r["passed"] for r in records] == [None, None, None]


def test_words_still_in_a_file_are_found_in_raw_bytes_and_inside_parquet(tmp_path):
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    (tmp_path / "log").write_bytes(b"..QzvxkBulk..")
    pq.write_table(pa.table({"text": ["some qzvxklate words " * 50]}), tmp_path / "x.parquet",
                   compression="zstd")
    assert holding(tmp_path, "qzvxkbulk") == ["log"]
    assert holding(tmp_path, "qzvxklate") == ["x.parquet"]
    assert holding(tmp_path, "absent") == []


def test_words_compressed_inside_a_lance_file_are_found(tmp_path):
    pa = pytest.importorskip("pyarrow")
    lance = pytest.importorskip("lance")
    words = "the billing cutover moved because the contract is not signed and the team agreed".split()
    text = [f"note {i}\n" + " ".join(words[(i + j) % len(words)] for j in range(60)) for i in range(200)]
    text[77] += " qzvxkbulk"
    rows = pa.table({"text": text})
    lance.write_dataset(rows, tmp_path / "t.lance")
    files = (tmp_path / "t.lance" / "data").glob("*.lance")
    assert not any(b"qzvxkbulk" in f.read_bytes() for f in files)       # compressed: a raw search misses it
    lance.dataset(tmp_path / "t.lance").delete("text LIKE '%qzvxkbulk%'")     # marked deleted, not removed
    assert [name for name in holding(tmp_path, "qzvxkbulk") if name.endswith(".lance")]


# --- resume -------------------------------------------------------------------------------------

KEY = {"design": "sqlite", "size": 1000, "rep": 0, "phase": "load", "config": "x"}


def test_a_finished_step_is_not_run_again(tmp_path):
    path = tmp_path / "r.jsonl"
    assert not Results(path).done(KEY)
    Results(path).add(KEY, [{"type": "load", "seconds": 2.0}])
    again = Results(path)
    assert again.done(KEY)
    assert not again.done(KEY | {"rep": 1}) and not again.done(KEY | {"config": "y"})


def test_a_step_cut_off_while_writing_runs_again_and_does_not_spoil_the_next(tmp_path):
    path = tmp_path / "r.jsonl"
    path.write_text(json.dumps(KEY | {"type": "load", "seconds": 9.0}) + '\n{"design": "sq', "utf-8")
    cut = Results(path)
    assert not cut.done(KEY) and cut.finished() == []
    cut.add(KEY, [{"type": "load", "seconds": 2.0}])
    assert [r["seconds"] for r in Results(path).finished()] == [2.0]


def test_a_failed_step_runs_again(tmp_path):
    path = tmp_path / "r.jsonl"
    Results(path).fail(KEY, "out of memory")
    assert not Results(path).done(KEY) and Results(path).finished() == []


# --- cost ---------------------------------------------------------------------------------------

PRICES = {"disk_gb_month": 0.08, "backup_gb_month": 0.023, "answer_short": 0.008, "answer_long": 0.055}
USAGE = {"passages_per_person": 1000, "questions_per_person_day": 5, "working_days_month": 21,
         "searches_per_question": 6, "working_hours_day": 8, "peak_factor": 5, "cpu_usable": 0.5,
         "os_memory_gb": 4, "disk_headroom": 1.5, "min_disk_gb": 30, "documents_changed_month": 0.05,
         "p95_limit_s": 1.0, "standby_from_people": 100}
MACHINES = [{"name": "small", "memory_gb": 8, "vcpus": 4, "hour": 0.10},
            {"name": "medium", "memory_gb": 16, "vcpus": 4, "hour": 0.15},
            {"name": "wide", "memory_gb": 64, "vcpus": 8, "hour": 0.40}]
FAST = {1: 0.05, 8: 0.2, 20: 0.5}


def cost(**changes):
    inputs = {"passages": 10_000, "documents": 1_000, "disk_bytes": 40e9, "memory_bytes": 10e9,
              "search_cpu_s": 0.01, "update_cpu_s": 0.1, "search_s": 0.05, "p95_s": FAST,
              "threads": 4} | changes
    return monthly(**inputs, prices=PRICES, usage=USAGE, machines=MACHINES)


def test_monthly_cost_is_one_machine_and_a_standby_for_a_large_company():
    c = cost(passages=1_000_000, search_cpu_s=0.001)                        # 1000 people
    assert (c["works"], c["machine"], c["machines"]) == (True, "medium", 2)  # 4 + 10 GB needs 16
    assert c["compute"] == pytest.approx(2 * 0.15 * 730)
    assert c["disk"] == pytest.approx(2 * 60 * 0.08)                         # 40 GB and headroom
    assert c["backup"] == pytest.approx(40 * 0.023)                          # without headroom
    assert c["infrastructure"] == pytest.approx(c["compute"] + c["disk"] + c["backup"])
    assert c["llm_short"] == pytest.approx(105_000 * 0.008)
    assert c["llm_long"] == pytest.approx(105_000 * 0.055)


def test_a_small_team_has_no_standby():
    c = cost()                                                              # 10 people
    assert c["machines"] == 1 and c["compute"] == pytest.approx(0.15 * 730)
    assert c["disk"] == pytest.approx(60 * 0.08)


def test_a_small_index_still_pays_for_the_smallest_disk_and_machine():
    c = cost(disk_bytes=1e6, memory_bytes=1e8)
    assert c["machine"] == "small" and c["disk"] == pytest.approx(30 * 0.08)


def test_no_machine_with_more_cores_than_measured_is_priced():
    assert cost(threads=2)["works"] is False


def test_a_smaller_machine_must_meet_the_limit_at_the_slowest_it_could_be():
    # Measured on 8 cores; on 4 a search takes at most twice as long.
    assert cost(threads=8)["machine"] == "medium"
    assert cost(threads=8, p95_s={1: 0.6, 8: 0.7, 20: 0.8})["machine"] == "wide"


@pytest.mark.parametrize("changes, why", [
    ({"memory_bytes": 100e9}, "memory"),
    # 1000 people make 630,000 searches a month: 5.2 a second at the peak.
    ({"passages": 1_000_000, "search_cpu_s": 1.0}, "processor"),
    ({"p95_s": {1: 1.5, 8: 2.0, 20: 3.0}}, "95th percentile"),
    ({"passages": 1_000_000, "search_cpu_s": 0.001, "search_s": 5.0}, "at once"),
])
def test_a_design_that_misses_the_limit_has_no_price(changes, why):
    c = cost(**changes)
    assert c["works"] is False and why in c["why"] and c["infrastructure"] is None


def test_the_p95_at_the_peak_number_of_searches_at_once_is_the_one_that_counts():
    # 5.2 searches a second lasting 1 s each: about 6 at once, so the figure for 8 applies.
    busy = {"passages": 1_000_000, "search_cpu_s": 0.001, "search_s": 1.0}
    assert cost(**busy, p95_s={1: 0.1, 8: 0.9, 20: 3.0})["works"] is True
    assert cost(**busy, p95_s={1: 0.1, 8: 1.1, 20: 3.0})["works"] is False


# --- ties and crossing points -------------------------------------------------------------------


def line(*values):
    return {10 ** (i + 3): (v, False) for i, v in enumerate(values)}


def test_a_lead_within_a_fifth_is_a_tie_and_draws_no_crossing():
    assert crossings(line(100, 110), line(110, 100)) == []


def test_a_clear_change_of_lead_is_one_crossing():
    [found] = crossings(line(10, 1000), line(100, 100))
    assert found["x"] == pytest.approx(10 ** 3.5) and found["estimated"] is False
    assert found["lower_after"] == "b"


def test_a_crossing_through_a_tie_is_still_found_and_marked_if_estimated():
    a, b = line(10, 100, 1000), line(100, 100, 100)
    a[10**5] = (1000, True)
    [found] = crossings(a, b)
    assert found["x"] == pytest.approx(10**4) and found["estimated"] is True


def test_no_crossing_where_the_repetitions_overlap():
    def spread(values, low, high):
        return {10 ** (i + 3): (v, False, (v * low, v * high)) for i, v in enumerate(values)}
    assert crossings(spread((10, 1000), 1, 1), spread((100, 100), 1, 1))
    assert crossings(spread((10, 1000), 0.05, 20), spread((100, 100), 0.05, 20)) == []


# --- estimates and made-up sizes ----------------------------------------------------------------


def test_only_what_grew_over_the_measured_sizes_is_extended():
    assert extend([(1_000, 2.0), (10_000, 20.0)], 100_000) == pytest.approx(200.0)
    assert extend([(1_000, 9.0), (10_000, 8.0)], 100_000) is None      # flat or falling: no line to draw
    assert extend([(1_000, 9.0), (10_000, 10.0)], 100_000) is None     # within a fifth: noise


def test_sizes_above_the_real_documents_repeat_them_with_new_words(tmp_path):
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq
    from corpus import documents

    vowels = ("ai", "ea", "oa", "ou", "ie", "ue", "ay", "oy")
    words = " ".join(a + b + "ter" for a in "bcdfghklmn" for b in vowels)
    pq.write_table(pa.table({"doc_id": ["a", "b"], "title": ["t", "u"], "body": [words, words]}),
                   tmp_path / "d.parquet")
    docs = [d for batch in documents(tmp_path / "d.parquet", 7, 10, batch=3) for d in batch]
    assert len(docs) == 7 and len({d.id for d in docs}) == 7
    vocabulary = [{w for d in docs[:n] for w in d.body.split()} for n in (2, 4, 6)]
    assert len(vocabulary[0]) < len(vocabulary[1]) < len(vocabulary[2])


def rows_for(sizes):
    values = ["passages", "load_s", "load_whole_s", "disk", "disk_whole", "memory", "upkeep_s", "update_cpu"]
    for share in ("0.001", "0.1", "1"):
        values += [f"search_{share}_{n}_{p}" for n in (1, 8, 20) for p in ("p50", "p95")]
        values += [f"search_{share}_1_cpu", f"search_{share}_1_loaded"]
    return {("lancedb", size): {key: [size * 4.0 if key == "passages" else size / 10] for key in values}
            for size in sizes}


def test_no_estimate_past_ten_times_the_largest_measured_size():
    found = points(rows_for([1_000, 10_000]), [100_000, 500_000])["lancedb"]
    assert sorted(found) == [1_000, 10_000, 100_000]


def test_designs_that_cost_the_same_are_said_to():
    def priced(dollars):
        return {1000: {"cost": {"works": True, "infrastructure": dollars}}}
    [said] = same_price({"a": priced(68.2), "b": priced(68.4), "c": priced(130.0)})
    assert "a, b" in said and "c" not in said.split(":")[0].split()
    assert "same price; choose on speed, access and upkeep" in said


def test_only_the_latest_version_of_a_size_is_reported():
    records = [{"design": "x", "size": 1, "config": "old", "type": "load"},
               {"design": "x", "size": 2, "config": "old", "type": "load"},
               {"design": "x", "size": 1, "config": "new", "type": "load"}]
    assert latest(records) == records[1:]


def test_estimated_faint_lines_are_dashed(tmp_path):
    panel = Panel("t", "ms", {"sqlite": [(10, 1.0, False, None), (100, 2.0, True, None)]}, [], set(), [],
                  [], {"sqlite": [(10, 3.0, False), (100, 4.0, True)]}, "faint")
    write_chart(tmp_path / "c.svg", panel)
    drawn = (tmp_path / "c.svg").read_text("utf-8").splitlines()
    faint = [line for line in drawn if 'opacity="0.45"' in line]
    assert faint and all("stroke-dasharray" in line for line in faint)


def test_estimated_memory_stops_at_the_configured_limit():
    found = points(rows_for([1_000, 10_000]), [100_000], caps={"lancedb": 5_000.0})["lancedb"]
    assert found[100_000]["memory"] == 5_000.0 and found[10_000]["memory"] == 1_000.0


def test_an_access_removal_still_showing_fails_the_design():
    records = [{"design": "x", "size": 1000, "type": "revoke", "p50_ms": 1.0, "still_shown": 1}]
    assert verdict(summarise([r | {"phase": "use"} for r in records])["x", 1000]["check_revoke"]) == "NO"


# --- limits -------------------------------------------------------------------------------------

FINE = {"cache": int(1e9), "disk_free": 60 * 2**30, "memory_free": 10 * 2**30}


@pytest.mark.parametrize("changes, said", [
    ({}, None), ({"cache": int(26e9)}, "cache folder"), ({"disk_free": 29 * 2**30}, "free on the disk"),
    ({"memory_free": 3 * 2**30}, "memory free")])
def test_the_limits_are_noticed_when_crossed(changes, said):
    found = limits.crossed(**FINE | changes)
    assert found is None if said is None else said in found


@pytest.mark.parametrize("need_disk, need_memory, said", [
    (int(1e9), int(1e9), None), (int(25e9), 0, "cache folder"), (40 * 2**30, 0, "disk"),
    (0, 7 * 2**30, "memory")])
def test_a_step_that_would_cross_a_limit_does_not_fit(need_disk, need_memory, said):
    found = limits.does_not_fit(need_disk, need_memory, **FINE)
    assert found is None if said is None else said in found


def test_expected_need_grows_with_size_and_memory_stops_at_the_limit():
    small, large = limits.expected(1_000, 1_000.0, 4e9), limits.expected(500_000, 1_000.0, 4e9)
    assert small[0] < large[0] and large[0] >= 500_000 * 1_000
    assert small[1] < large[1] <= 4e9 + 1e9


# --- runs that survive a stop -------------------------------------------------------------------


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """run.run with the workers, the corpus and the machine replaced. Returns what was called."""
    calls, state = [], {"stop": set(), "unfit": set(), "crowded": {}, "seen": []}

    def work(command, cache):
        phase, name, folder = command[2], command[3], Path(command[5])
        calls.append((phase, name))
        state["seen"].append((phase, sorted(p.name.split("-")[0] for p in folder.parent.iterdir()
                                            if p.is_dir()), folder.name))
        if (phase, name) in state["stop"]:
            (folder / "index").write_text("half changed")
            raise KeyboardInterrupt
        if state["crowded"].get((phase, name), 0):
            state["crowded"][phase, name] -= 1
            (folder / "index").write_text("half changed")
            raise run.Crowded("other programs hold the memory")
        if phase == "load":
            (folder / "index").write_text("built")
        elif phase == "use":
            assert (folder / "index").read_text() == "built"
        return 0, [{"type": phase}], ""

    monkeypatch.setattr(run, "work", work)
    monkeypatch.setattr(run, "machine", lambda cache: {})
    monkeypatch.setattr(run, "versions", dict)
    monkeypatch.setattr(run, "prepare", lambda size, cache, source: (tmp_path / "docs", 10**6))
    monkeypatch.setattr(run.limits, "check", lambda *a, **k: None)
    monkeypatch.setattr(run, "why_not", lambda name, *rest:
                        run.Stopped("no room") if name in state["unfit"] else None)
    monkeypatch.setattr(run, "PAUSE", 0.0)
    args = argparse.Namespace(sizes=[1000], designs=["sqlite", "lancedb"], reps=1, containers=10,
                              max_chars=None, seed=7, threads=4, cores=[0, 1, 2, 3],
                              results=tmp_path / "r.jsonl",
                              cache=tmp_path / "cache", source=None, keep=False)
    return args, calls, state


def test_a_stop_during_measuring_does_not_load_again(harness):
    args, calls, state = harness
    state["stop"] = {("use", "sqlite")}
    with pytest.raises(KeyboardInterrupt):
        run.run(args)
    state["stop"], calls[:] = set(), []
    run.run(args)
    assert ("load", "sqlite") not in calls and ("use", "sqlite") in calls


def test_a_design_that_does_not_fit_is_recorded_and_the_next_one_runs(harness):
    args, calls, state = harness
    state["unfit"] = {"sqlite"}
    run.run(args)
    assert ("load", "sqlite") not in calls and ("use", "lancedb") in calls
    [said] = Results(args.results).not_fitting()
    assert said["design"] == "sqlite" and said["reason"] == "no room"


def test_only_one_design_on_disk_and_only_our_own_folders_are_deleted(harness):
    args, calls, state = harness
    theirs = args.cache / "built" / "someone-elses"
    theirs.mkdir(parents=True)
    state["stop"] = {("use", "sqlite")}
    with pytest.raises(KeyboardInterrupt):
        run.run(args)
    state["stop"], args.designs = {("use", "lancedb")}, ["lancedb"]
    with pytest.raises(KeyboardInterrupt):
        run.run(args)
    left = {p.name.split("-")[0] for p in (args.cache / "built").iterdir() if p.is_dir()}
    assert left == {"lancedb", "someone"} and theirs.exists()


# --- the designs --------------------------------------------------------------------------------

DOCS = [Doc("a", 0, "t", "apple pear plum"), Doc("b", 1, "t", "apple apple fig"),
        Doc("c", 0, "t", "pear fig")]


def loaded(name, folder):
    try:
        design = open_design(name, folder)
    except Missing as error:
        pytest.skip(str(error))
    design.load([DOCS])
    return design


def test_duckdb_uses_a_stated_number_of_threads(tmp_path):
    design = loaded("duckdb-sql", tmp_path)
    assert design.all("SELECT current_setting('threads')") == [(4,)]
    assert design.SETTINGS["threads"] == 4
    design.close()


def test_ducklake_reads_the_postings_once_and_leaves_an_empty_table_alone(tmp_path, monkeypatch):
    design, plain = loaded("ducklake", tmp_path / "lake"), loaded("duckdb-sql", tmp_path / "duck")
    said = []
    real = design.all
    monkeypatch.setattr(design, "all", lambda sql, values=(): said.append(sql) or real(sql, values))

    def found(of):
        return [(h.item, round(h.score, 6)) for h in of.search("apple pear fig", {0, 1}, 10)]

    assert found(design) == found(plain)
    assert said[-1].count("lake.postings") == 1 and "lake.recent" not in said[-1]
    for each in (design, plain):
        each.update([Doc("d", 0, "t", "apple fig fig")])
    assert found(design) == found(plain) and "lake.recent" in said[-1]
    design.close()
    plain.close()


def test_lancedb_is_given_its_memory_limit(tmp_path):
    design = loaded("lancedb", tmp_path)
    assert "memory_cap_bytes" not in design.SETTINGS and design.db_session is not None


def test_sqlite_runs_the_products_own_upkeep(tmp_path, monkeypatch):
    import design_sqlite
    design = loaded("sqlite", tmp_path)
    done = []

    def upkeep(store, index):
        done.append((store is design.store, index is design.index))
        yield
        done.append("again")
        yield
    monkeypatch.setattr(design_sqlite, "PRODUCT_UPKEEP", upkeep)
    design.settle()
    assert done == [(True, True), "again"]                  # until the product says nothing is left
    monkeypatch.setattr(design_sqlite, "PRODUCT_UPKEEP", None)
    monkeypatch.setattr(design.store, "maintain", lambda step: None, raising=False)
    with pytest.raises(RuntimeError, match="upkeep"):     # not silently measured without it
        design.settle()
    design.close()


def test_sqlite_index_only_leaves_out_what_the_others_do_not_store(tmp_path):
    design = loaded("sqlite", tmp_path / "whole")
    many = [Doc(f"d{i}", i % 3, "title", f"word{i} " * 50) for i in range(100)]
    design.update(many)
    design.close()
    index_only = design.load_index_only(tmp_path / "part", [many])
    assert 0 < index_only < (tmp_path / "whole" / "index.db").stat().st_size


def test_a_design_that_used_the_memory_is_told_from_other_programs():
    gib = 2**30
    assert run.own_fault(free_before=10 * gib, used=7 * gib) is True
    assert run.own_fault(free_before=10 * gib, used=1 * gib) is False


def test_low_memory_from_elsewhere_is_waited_out_from_the_clean_copy(harness):
    args, calls, state = harness
    state["crowded"] = {("use", "sqlite"): 2}
    run.run(args)
    assert calls.count(("use", "sqlite")) == 3 and calls.count(("load", "sqlite")) == 1
    assert Results(args.results).not_fitting() == []


def test_memory_that_stays_low_ends_the_run_and_keeps_the_clean_copy(harness):
    args, calls, state = harness
    state["crowded"] = {("use", "sqlite"): 10**6}
    with pytest.raises(run.Crowded):
        run.run(args)
    assert Results(args.results).not_fitting() == []
    assert any(p.name.endswith("-clean") for p in (args.cache / "built").iterdir())
    state["crowded"], calls[:] = {}, []
    run.run(args)
    assert ("load", "sqlite") not in calls


def test_the_index_alone_is_built_after_the_whole_store_is_deleted(harness):
    args, calls, state = harness
    run.run(args)
    [(_, folders, name)] = [s for s in state["seen"] if s[0] == "index_only"]
    assert folders == ["sqlite"] and name.endswith("-index-only")      # only its own empty folder
    assert [c for c in calls if c[0] == "index_only"] == [("index_only", "sqlite")]


def test_the_full_text_extension_is_left_out_at_500k(harness):
    args, calls, _ = harness
    args.sizes, args.designs = [500_000], ["duckdb-fts", "sqlite"]
    run.run(args)
    assert ("load", "duckdb-fts") not in calls and ("load", "sqlite") in calls


def test_the_resume_key_follows_the_product_and_the_packages(harness, monkeypatch):
    args, _, _ = harness
    before = run.resume_key(args)
    monkeypatch.setattr(run, "product_commit", lambda: "another")
    changed = run.resume_key(args)
    monkeypatch.setattr(run, "versions", lambda: {"duckdb": "9"})
    assert len({before[1], changed[1], run.resume_key(args)[1]}) == 3


def test_deleting_is_tried_again_while_a_file_is_held(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    held = (folder / "a").open("w")       # Windows will not delete an open file
    threading.Timer(0.6, held.close).start()
    run.remove_tree(folder, pause=0.2)
    assert not folder.exists()


SLEEPER = "import time; time.sleep(60)"


def gone(pid: int, within: float = 15) -> bool:
    until = time.time() + within
    while time.time() < until:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.1)
    return False


def test_stopping_a_worker_stops_what_it_started():
    code = ("import subprocess, sys, time\n"
            f"print(subprocess.Popen([sys.executable, '-c', {SLEEPER!r}]).pid, flush=True)\ntime.sleep(60)")
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    child = int(parent.stdout.readline())
    run.kill_tree(parent)
    assert gone(child) and gone(parent.pid)


def test_a_worker_stops_by_itself_when_the_runner_is_gone():
    runner = subprocess.Popen([sys.executable, "-c", SLEEPER])
    here = str(Path(__file__).parent)
    child = subprocess.Popen([sys.executable, "-c", f"import sys, time; sys.path.insert(0, {here!r})\n"
                              f"import worker; worker.stop_with({runner.pid}); time.sleep(60)"])
    try:
        assert child.poll() is None
        time.sleep(2)
        runner.kill()
        runner.wait()
        assert child.wait(20) == worker.ORPHANED
    finally:
        run.kill_tree(child)
        runner.kill()


class Busy:
    """Counts searches running at once."""

    def __init__(self):
        self.running, self.lock, self.at_start = 0, threading.Lock(), []

    def readable(self, reader):
        return frozenset({0})

    def search(self, query, containers, limit):
        with self.lock:
            self.running += 1
            self.at_start.append(self.running)
        time.sleep(0.002 + 0.004 * (len(self.at_start) % 3))
        with self.lock:
            self.running -= 1
        return []


def test_twenty_at_once_keeps_twenty_searches_running():
    design = Busy()
    found = worker.cell(design, ["r"], ["q"] * 7, 20)
    assert found["samples"] >= 600 and max(design.at_start) == 20
    steady = sorted(design.at_start[worker.WARMUP + 40:worker.WARMUP + 600])
    assert steady[len(steady) // 20] >= 18
    assert found["p95_low_ms"] <= found["p95_ms"] <= found["p95_high_ms"] <= found["max_ms"]


def test_the_fastest_cores_are_picked_but_not_two_of_one_pair():
    speeds = {0: 1.0, 1: 1.0, 2: 5.0, 3: 4.9, 4: 4.0, 5: 3.9, 6: 2.0, 7: 0.5}
    assert cores.fastest(speeds, 3) == [2, 4, 6]
