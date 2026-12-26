import json
from datetime import UTC, datetime

import pytest
from evals_fakes import question

from indexer.evals.datasets import (
    DatasetError,
    _stored,
    clean_gmail,
    data_root,
    item_id,
    pick_documents,
    saga_doc,
    saga_question,
    split_ids,
    to_item,
)


def test_gmail_list_text_becomes_plain_lines():
    assert clean_gmail(repr(["From: a\nHi", "From: b\nYo"])) == "From: a\nHi\n\n---\n\nFrom: b\nYo"
    assert clean_gmail("From: a\nHi") == "From: a\nHi"
    assert clean_gmail("[not a list") == "[not a list"
    assert clean_gmail("[__import__('os').getcwd()]") == "[__import__('os').getcwd()]"


def test_split_is_fixed_stratified_and_disjoint():
    questions = [question(n, kind="rare" if n % 10 == 0 else "basic") for n in range(100)]
    dev, sealed = split_ids(questions, dev=40)
    assert split_ids(list(reversed(questions)), dev=40) == (dev, sealed)
    assert not dev & sealed and len(dev | sealed) == 100
    kinds = {q.id: q.type for q in questions}
    assert sum(kinds[i] == "rare" for i in dev) == 4 and len(dev) == 40


def test_subset_holds_all_gold_hard_distractors_and_random_background():
    qs = [question(0, ("d1", "d2")), question(1, ("d3",))]
    ranked = {"q0": ["d9", "d8", "d7"], "q1": ["d3", "d6"]}
    every = [f"d{n}" for n in range(1000)]
    ids = pick_documents(every, qs, ranked, hard=2, background=50, seed=1)
    assert {"d1", "d2", "d3", "d9", "d8", "d6"} <= ids and len(ids) == 56
    assert ids == pick_documents(list(reversed(every)), qs, ranked, hard=2, background=50, seed=1)
    assert pick_documents(every, qs, ranked, hard=2, background=None, seed=1) == set(every)


def test_saga_documents_take_container_title_and_date_from_the_record():
    slack = saga_doc("source/slack/proj-1-x/2027-06-30.json", "slack", "user: U1\nhello")
    assert (slack.channel, slack.title) == ("proj-1-x", "#proj-1-x 2027-06-30")
    assert slack.created == datetime(2027, 6, 30, tzinfo=UTC)
    page = saga_doc(
        "source/confluence/page/2.json",
        "confluence",
        "id: 2\ntitle: Current position\nspaceId: 59\ncreatedAt: 2027-06-30T16:06:46.000Z\nbody",
    )
    assert page.title == "Current position" and page.channel == "space 59"
    assert page.created.day == 30
    mail = saga_doc(
        "source/email/thread/db2e__01-x.eml",
        "email",
        "Date: Tue, 24 Mar 2026 09:01:30 +0000\r\nSubject: Triage\r\n\r\nHi",
    )
    assert mail.title == "Triage" and mail.created == datetime(2026, 3, 24, 9, 1, 30, tzinfo=UTC)
    odd = saga_doc("source/hris/case/1.json", "hris", "createdAt: not a date")
    assert odd.created.year == 2026


def test_saga_question_uses_sufficient_sets():
    q = saga_question(
        {"question_id": "multihop/run-1", "question": "Q?"},
        {
            "answer": "A",
            "answer_subfacts": [{"text": "f1"}],
            "known_sufficient_file_sets": [["p1", "p2"], ["p3"]],
        },
    )
    assert q.gold == (frozenset({"p1", "p2"}), frozenset({"p3"})) and q.type == "multihop"


def test_item_ids_hide_the_original_name():
    item = to_item(saga_doc("source/slack/c/2027-06-30.json", "slack", "x"), "slack:c")
    assert item.id == item_id("slack", "source/slack/c/2027-06-30.json")
    assert "2027" not in item.id and item.kind == "message" and item.container_id == "slack:c"


def test_data_path_must_be_given(monkeypatch, tmp_path):
    monkeypatch.delenv("INDEXER_BENCH_DATA", raising=False)
    with pytest.raises(DatasetError):
        data_root(None)
    monkeypatch.setenv("INDEXER_BENCH_DATA", str(tmp_path))
    assert data_root(None) == tmp_path
    with pytest.raises(DatasetError):
        data_root(tmp_path / "missing")


def test_question_round_trips_as_json():
    from indexer.evals.datasets import question_from_json, question_to_json

    q = question()
    assert question_from_json(json.loads(json.dumps(question_to_json(q)))) == q


def test_documents_read_from_a_file_equal_those_in_memory():
    docs = [saga_doc(f"source/slack/c/{n}.json", "slack", f"naïve text {n} 🙂\n" * n) for n in range(5)]
    stored = _stored(docs)
    assert [d.body for d in stored] == [d.body for d in docs]
    assert [(d.id, d.title, d.created) for d in stored] == [(d.id, d.title, d.created) for d in docs]
    assert not any(isinstance(d.text, str) for d in stored)
