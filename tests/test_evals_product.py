"""The benchmark over the product's real store, search and server process, on a made-up corpus."""

from contextlib import nullcontext
from dataclasses import replace

import pytest
from evals_fakes import docs, question

from indexer.evals.access import build_overlay, cases_for
from indexer.evals.arms import ARMS, Arm, variant
from indexer.evals.claude import CallFailure
from indexer.evals.datasets import Dataset, DatasetError, Doc, item_id
from indexer.evals.mcp_client import caller, ranking, read_text
from indexer.evals.product import Index, _open
from indexer.evals.report import summarise
from indexer.evals.runner import Runner, Settings

PLAN = "The Quarterly Routing Plan (QRP) covers LIMIT-9999."
DOCS = [*docs(120), Doc("terms", "linear", None, "routing plan", PLAN, docs(1)[0].created)]
QUESTIONS = [question(0, ("doc1", "doc2")), question(1, ("doc7",))]
IDS = frozenset({"q0", "q1"})
DATASET = Dataset("fake", QUESTIONS, DOCS, IDS, frozenset(), {"correctness": "", "fact": ""})
OVERLAY = build_overlay(DOCS, QUESTIONS, max_share=0.05)
CASES = cases_for(QUESTIONS, OVERLAY, (0.01, 0.1, 1.0))
REF = {d.id: item_id(d.source, d.id) for d in DOCS}
ARM = Arm("everything", "agent", extra_tools=True, terms="text")


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    return Index(tmp_path_factory.mktemp("index"), DATASET, OVERLAY)


@pytest.fixture(scope="module")
def running(index):
    """One server process for all tests: each start loads Python and the product again."""
    with index.serve(ARM, CASES) as endpoint:
        yield endpoint


def test_the_real_server_gives_each_case_exactly_its_access(running):
    for case in CASES:
        call = caller(running.url, running.token(case))
        readable = {REF[d] for d, c in OVERLAY.container_of.items() if c in OVERLAY.readable(case)}
        found = set(ranking(call, "limit for case", 500))
        assert found and found <= readable
        for doc in OVERLAY.gold[case.question]:
            if case.withheld and doc == OVERLAY.withheld[case.question]:
                with pytest.raises(CallFailure, match="No readable source"):
                    read_text(call, REF[doc])
            else:
                assert f"LIMIT-{doc[3:]:0>4}" in read_text(call, REF[doc])


def test_a_retrieval_run_end_to_end_without_leaks(running, tmp_path):
    settings = Settings("none", "none", workers=2)
    runner = Runner(DATASET, OVERLAY, tmp_path, lambda arm, cases: nullcontext(running), None, settings)
    assert runner.run([ARMS["bm25"]], CASES) == {"done": len(CASES), "failed": 0, "skipped": 0}
    arm = summarise(tmp_path, DATASET, "t")["arms"]["bm25"]
    assert arm["leaks"]["cases_checked"] == len(CASES) and arm["leaks"]["cases_with_leaks"] == 0
    assert arm["missing"] == 0


def test_terms_as_text_reach_only_people_who_can_read_their_source(running):
    place = OVERLAY.container_of["terms"]
    seen = {place in OVERLAY.readable(case) for case in CASES}
    assert seen == {True, False}
    for case in CASES:
        shown = "QRP stands for Quarterly Routing Plan" in running.terms_text(case)
        assert shown == (place in OVERLAY.readable(case)), case


def test_one_index_serves_one_run_at_a_time(running, index):
    with pytest.raises(RuntimeError, match="Another benchmark run"):
        with index.serve(ARM, CASES[:1]):
            pass


def test_an_index_of_another_corpus_is_refused(running, index):
    fewer = DOCS[:-1]
    other = Dataset("other", QUESTIONS, fewer, IDS, frozenset(), {})
    with pytest.raises(DatasetError, match="different corpus"):
        Index(index._folder, other, build_overlay(fewer, QUESTIONS, max_share=0.05)).build(ARM)


def test_an_index_of_changed_text_or_an_unfinished_one_is_not_reused(index, tmp_path, monkeypatch):
    small = [d for d in DOCS[:12]]
    questions = [question(0, ("doc1",))]

    def made(docs):
        data = Dataset("s", questions, docs, frozenset({"q0"}), frozenset(), {})
        return Index(tmp_path / "index", data, build_overlay(docs, questions, max_share=0.5))

    def stop(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("indexer.evals.product.bench_terms", stop)
        with pytest.raises(KeyboardInterrupt):
            made(small).build(ARMS["bm25"])
    changed = [replace(small[0], body="other text"), *small[1:]]
    with pytest.raises(DatasetError, match="different corpus"):
        made(changed).build(ARMS["bm25"])
    assert made(small).build(ARMS["bm25"]) and not made(small).build(ARMS["bm25"])


def test_an_index_folder_inside_a_repository_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(DatasetError, match="repository"):
        Index(tmp_path / "index", DATASET, OVERLAY).build(ARMS["bm25"])


def test_an_arms_search_settings_reach_the_search(index):
    home = index.home(ARMS["bm25"])
    index.build(ARMS["bm25"])
    app = _open(home, variant("deep=bm25,candidates=321"))
    try:
        assert app.searcher.config.candidates == 321
    finally:
        app.close()
    with pytest.raises(TypeError, match="no_such_setting"):
        _open(home, variant("odd=bm25,no_such_setting=1")).close()
