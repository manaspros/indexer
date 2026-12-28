"""Run with the experiment's environment: python -m pytest experiments/scaling"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import limits
import pytest
import run
from base import Doc, Hit, Missing
from checks import run_access
from cost import monthly
from designs import open_design
from report import crossings, extend, points, summarise, verdict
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
         "p95_limit_s": 1.0}
MACHINES = [{"name": "small", "memory_gb": 8, "vcpus": 4, "hour": 0.10},
            {"name": "medium", "memory_gb": 16, "vcpus": 4, "hour": 0.15},
            {"name": "wide", "memory_gb": 64, "vcpus": 8, "hour": 0.40}]
FAST = {1: 0.05, 8: 0.2, 20: 0.5}


def cost(**changes):
    inputs = {"passages": 10_000, "documents": 1_000, "disk_bytes": 40e9, "memory_bytes": 10e9,
              "search_cpu_s": 0.01, "update_cpu_s": 0.1, "search_s": 0.05, "p95_s": FAST,
              "threads": 4} | changes
    return monthly(**inputs, prices=PRICES, usage=USAGE, machines=MACHINES)


def test_monthly_cost_is_one_machine_and_a_standby():
    c = cost()
    assert c["people"] == pytest.approx(10)
    assert c["answers"] == pytest.approx(10 * 5 * 21)
    assert (c["works"], c["machine"]) == (True, "medium")                    # 4 + 10 GB needs 16
    assert c["compute"] == pytest.approx(2 * 0.15 * 730)
    assert c["disk"] == pytest.approx(2 * 60 * 0.08)                         # 40 GB and headroom
    assert c["backup"] == pytest.approx(40 * 0.023)                          # without headroom
    assert c["infrastructure"] == pytest.approx(c["compute"] + c["disk"] + c["backup"])
    assert c["llm_short"] == pytest.approx(1050 * 0.008)
    assert c["llm_long"] == pytest.approx(1050 * 0.055)


def test_a_small_index_still_pays_for_the_smallest_disk_and_machine():
    c = cost(disk_bytes=1e6, memory_bytes=1e8)
    assert c["machine"] == "small" and c["disk"] == pytest.approx(2 * 30 * 0.08)


def test_only_machines_with_the_measured_thread_count_are_priced():
    assert cost(threads=8)["machine"] == "wide"
    assert cost(threads=2)["works"] is False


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
    calls, state = [], {"stop": set(), "unfit": set()}

    def work(command, cache):
        phase, name, folder = command[2], command[3], Path(command[5])
        calls.append((phase, name))
        if (phase, name) in state["stop"]:
            (folder / "index").write_text("half changed")
            raise KeyboardInterrupt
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
                        "no room" if name in state["unfit"] else None)
    args = argparse.Namespace(sizes=[1000], designs=["sqlite", "lancedb"], reps=1, containers=10,
                              max_chars=None, seed=7, threads=4, results=tmp_path / "r.jsonl",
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
    assert design.SETTINGS["memory_cap_bytes"] == 4 * 2**30 and design.db_session is not None


def test_sqlite_calls_the_upkeep_the_product_does_and_nothing_else(tmp_path, monkeypatch):
    design = loaded("sqlite", tmp_path)
    called = []
    monkeypatch.setattr(design.index, "compact", lambda *a: called.append("compact"))
    design.settle()
    assert called == []                 # the product runs no upkeep by itself today
    monkeypatch.setattr(design.store, "upkeep", lambda: called.append("upkeep"), raising=False)
    design.settle()
    assert called == ["upkeep"]
    design.close()


def test_sqlite_index_only_leaves_out_what_the_others_do_not_store(tmp_path):
    design = loaded("sqlite", tmp_path / "whole")
    many = [Doc(f"d{i}", i % 3, "title", f"word{i} " * 50) for i in range(100)]
    design.update(many)
    design.close()
    index_only = design.load_index_only(tmp_path / "part", [many])
    assert 0 < index_only < (tmp_path / "whole" / "index.db").stat().st_size
