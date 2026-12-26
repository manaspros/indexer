"""The benchmark over the product's real store, search and server process, on a made-up corpus."""
import pytest
from evals_fakes import docs, question

from indexer.evals.access import Case, build_overlay, cases_for
from indexer.evals.arms import ARMS, Arm
from indexer.evals.claude import CallFailure
from indexer.evals.datasets import Dataset, Doc, item_id
from indexer.evals.mcp_client import caller, ranking, read_text
from indexer.evals.product import Index
from indexer.evals.report import summarise
from indexer.evals.runner import Runner, Settings

EXTRA = Doc("terms", "linear", None, "routing plan", "The Quarterly Routing Plan (QRP) covers LIMIT-9999.",
            docs(1)[0].created)
DOCS = [*docs(120), EXTRA]
QUESTIONS = [question(0, ("doc1", "doc2")), question(1, ("doc7",))]
DATASET = Dataset("fake", QUESTIONS, DOCS, frozenset({"q0", "q1"}), frozenset(), {"correctness": "", "fact": ""})
OVERLAY = build_overlay(DOCS, QUESTIONS, max_share=0.05)
CASES = cases_for(QUESTIONS, OVERLAY, (0.1, 1.0))
REF = {d.id: item_id(d.source, d.id) for d in DOCS}


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    return Index(tmp_path_factory.mktemp("index"), DATASET, OVERLAY)


def test_the_real_server_gives_each_case_exactly_its_access(index):
    with index.serve(ARMS["agent+entity"], CASES) as running:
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


def test_a_retrieval_run_end_to_end_without_leaks(index, tmp_path):
    runner = Runner(DATASET, OVERLAY, tmp_path, index.serve, None, Settings("none", "none", workers=2))
    assert runner.run([ARMS["bm25"]], CASES) == {"done": len(CASES), "failed": 0, "skipped": 0}
    run = summarise(tmp_path, DATASET, "t")
    assert run["arms"]["bm25"]["leaks"] == {"cases_checked": len(CASES), "cases_with_leaks": 0}
    assert run["arms"]["bm25"]["missing"] == 0


def test_terms_as_text_reach_only_people_who_can_read_their_source(index):
    can = Case("q0", 1.0)
    cannot = next(c for c in (Case(q.id, 0.01) for q in QUESTIONS)
                  if OVERLAY.container_of["terms"] not in OVERLAY.readable(c))
    with index.serve(Arm("t", "agent", terms="text"), [can, cannot]) as running:
        assert "QRP stands for Quarterly Routing Plan" in running.terms_text(can)
        assert "QRP" not in running.terms_text(cannot)


def test_one_index_serves_one_run_at_a_time(index):
    with index.serve(ARMS["bm25"], CASES[:1]):
        with pytest.raises(RuntimeError, match="Another benchmark run"):
            with index.serve(ARMS["bm25"], CASES[:1]):
                pass


def test_an_index_of_another_corpus_is_refused(index):
    index.build(ARMS["bm25"])
    other = Dataset("other", QUESTIONS, DOCS[:-1], frozenset(), frozenset(), {})
    with pytest.raises(ValueError, match="different corpus"):
        Index(index._folder, other, build_overlay(DOCS[:-1], QUESTIONS, max_share=0.05)).build(ARMS["bm25"])
