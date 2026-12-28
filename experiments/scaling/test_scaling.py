"""Run with the experiment's environment: python -m pytest experiments/scaling"""
from __future__ import annotations

import json

import pytest
from base import Doc, Hit
from checks import check_no_forbidden, check_order_unchanged
from cost import monthly
from report import crossings, extend
from residue import holding
from results import Results

# --- access checks ------------------------------------------------------------------------------


class Memory:
    """A correct design in memory, with switches that plant the two mistakes the checks look for."""

    def __init__(self, leak=False, shared_statistics=False):
        self.docs, self.grants = {}, {}
        self.leak, self.shared = leak, shared_statistics

    def grant(self, reader, containers):
        self.grants[reader] = self.grants.get(reader, set()) | set(containers)

    def revoke(self, reader, container):
        self.grants[reader].discard(container)

    def readable(self, reader):
        return frozenset(self.grants.get(reader, ()))

    def update(self, docs):
        self.docs.update({d.id: d for d in docs})

    def settle(self):
        pass

    def search(self, query, containers, limit):
        visible = [d for d in self.docs.values() if self.leak or d.container in containers]
        counted = self.docs.values() if self.shared else visible
        df = {t: sum(t in d.body.split() for d in counted) for t in query.split()}
        scored = [(sum(d.body.split().count(t) / (1 + df[t]) for t in df), d.id) for d in visible]
        return [Hit(i, i, s) for s, i in sorted(scored, key=lambda x: (-x[0], x[1])) if s][:limit]

    def read(self, ids, containers):
        return {i: self.docs[i].body for i in ids if self.leak or self.docs[i].container in containers}


def filled(**mistakes):
    design = Memory(**mistakes)
    design.update([Doc("a", 0, "", "apple apple pear"), Doc("b", 0, "", "pear pear pear"),
                   Doc("c", 1, "", "apple pear secret")])
    design.grant("r", {0})
    return design


CONTAINER_OF = {"a": 0, "b": 0, "c": 1}
HIDDEN = [Doc(f"h{i}", 1, "", "apple " * 3) for i in range(20)]


def test_a_correct_design_passes_both_checks():
    design = filled()
    first = check_no_forbidden(design, ["r"], ["apple pear"], CONTAINER_OF.get)
    second = check_order_unchanged(design, "r", ["apple pear"], HIDDEN)
    assert first["passed"] and first["hits"] > 0
    assert second["passed"] and second["compared"] == 1


def test_a_passage_from_a_closed_container_is_caught():
    result = check_no_forbidden(filled(leak=True), ["r"], ["apple pear"], CONTAINER_OF.get)
    assert result["passed"] is False
    assert result["searched_forbidden"] > 0 and result["read_forbidden"] > 0


def test_hidden_text_that_reorders_results_is_caught():
    result = check_order_unchanged(filled(shared_statistics=True), "r", ["apple pear"], HIDDEN)
    assert result["passed"] is False and result["changed"] == 1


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


def test_a_check_that_saw_nothing_proves_nothing():
    assert check_no_forbidden(filled(), ["r"], ["zzz"], CONTAINER_OF.get)["passed"] is None
    assert check_order_unchanged(filled(), "r", ["zzz"], HIDDEN)["passed"] is None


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
         "os_memory_gb": 4, "disk_headroom": 1.5, "min_disk_gb": 30, "second_copy_from_people": 1000,
         "documents_changed_month": 0.05}
MACHINES = [{"name": "small", "memory_gb": 8, "vcpus": 2, "hour": 0.10},
            {"name": "medium", "memory_gb": 16, "vcpus": 2, "hour": 0.15},
            {"name": "wide", "memory_gb": 16, "vcpus": 8, "hour": 0.40}]


def cost(**changes):
    inputs = {"passages": 10_000, "documents": 1_000, "disk_bytes": 40e9, "memory_bytes": 10e9,
              "search_cpu_s": 0.01, "update_cpu_s": 0.1} | changes
    return monthly(**inputs, prices=PRICES, usage=USAGE, machines=MACHINES)


def test_monthly_cost_arithmetic():
    c = cost()
    assert c["people"] == pytest.approx(10)
    assert c["answers"] == pytest.approx(10 * 5 * 21)
    assert (c["machine"], c["machines"], c["fits"]) == ("medium", 1, True)   # 4 + 10 GB needs 16
    assert c["compute"] == pytest.approx(0.15 * 730)
    assert c["disk"] == pytest.approx(60 * 0.08)                             # 40 GB and headroom
    assert c["backup"] == pytest.approx(40 * 0.023)                          # without headroom
    assert c["infrastructure"] == pytest.approx(c["compute"] + c["disk"] + c["backup"])
    assert c["llm_short"] == pytest.approx(1050 * 0.008)
    assert c["llm_long"] == pytest.approx(1050 * 0.055)


def test_a_small_index_still_pays_for_the_smallest_disk_and_machine():
    c = cost(disk_bytes=1e6, memory_bytes=1e8)
    assert c["machine"] == "small" and c["disk"] == pytest.approx(30 * 0.08)


def test_processor_time_can_need_more_or_wider_machines():
    # 1000 people make 630,000 searches a month: 5.2 a second at the peak, 5.2 busy cores at 1 s each.
    c = cost(passages=1_000_000, search_cpu_s=1.0, update_cpu_s=0.0)
    # Two copies of 2 machines at 0.40 cost less than two copies of 6 at 0.15.
    assert (c["machine"], c["machines"]) == ("wide", 4)


def test_memory_no_machine_holds_is_said_so():
    assert cost(memory_bytes=100e9)["fits"] is False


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
