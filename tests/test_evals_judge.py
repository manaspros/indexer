import json

import pytest
from evals_fakes import question

from indexer.evals.claude import CallFailure, Reply
from indexer.evals.judge import (
    Claim,
    Judge,
    change_number,
    check_judge,
    cited_claims,
    passages,
    strip_citations,
)
from indexer.evals.prompts import ERB_CORRECTNESS, ERB_FACT

A, B = "slack:d" + "a" * 14, "github:d" + "b" * 14
ANSWER = f"The limit is 5 [{A}]. It rose in May [{A}, {B}] [{B}].\n- Unsourced line\n- Owner is Kim [{B}]"


class FakeModel:
    def __init__(self, *outputs):
        self.outputs, self.asked = list(outputs), []

    def ask(self, prompt, system, schema, model, server=None):
        self.asked.append((prompt, system, model))
        return Reply(self.outputs.pop(0), cost_usd=0.01)


def test_citations_are_removed_before_judging():
    assert strip_citations(ANSWER) == "The limit is 5. It rose in May.\n- Unsourced line\n- Owner is Kim"
    assert strip_citations("an array[3] stays") == "an array[3] stays"


def test_claims_keep_their_own_citations():
    assert cited_claims(ANSWER) == [
        Claim("The limit is 5", (A,)),
        Claim("It rose in May", (A, B, B)),
        Claim("Owner is Kim", (B,)),
    ]
    assert cited_claims("no citations") == []


@pytest.mark.parametrize(
    "prompts",
    [
        {"correctness": ERB_CORRECTNESS, "fact": ERB_FACT},
        {"correctness": "Saga correctness", "fact": "Saga fact"},
    ],
)
def test_one_call_judges_the_answer_and_one_its_citations(prompts):
    model = FakeModel(
        {"reason": "ok", "aligned": "yes", "covered": [True, False]},
        {"supported": [True, True, False], "admits_gap": False},
    )
    q = question()
    q = type(q)(**{**vars(q), "facts": ("FACT ONE", "other")})
    verdict = Judge(model, "judge-1", prompts).score(q, ANSWER, {A: "text a", B: "text b"})
    assert verdict.correct and verdict.complete == 0.5 and verdict.cost_usd == pytest.approx(0.02)
    first, second = (p + s for p, s, _ in model.asked)
    assert "FACT ONE" in first and A not in first and prompts["fact"][:9] in first
    assert prompts["correctness"][:9] in first and "text a" in second and "FACT ONE" not in second
    assert {m for *_, m in model.asked} == {"judge-1"}


def test_claims_without_a_matching_passage_are_checked_against_the_whole_source():
    long = "Intro.\n" + "filler words here. " * 400 + "The limit is 5 units. " + "more filler text. " * 400
    model = FakeModel(
        {"reason": "", "aligned": "yes", "covered": [True, True]},
        {"supported": [True, False, False], "admits_gap": True},
        {"supported": [True], "admits_gap": False},
    )
    prompts = {"correctness": "c", "fact": "f"}
    verdict = Judge(model, "j", prompts).score(question(), ANSWER, {A: long, B: "short"})
    first, again = (json.loads(p) for p, *_ in model.asked[1:])
    assert "The limit is 5 units" in first["sources"][A] and len(first["sources"][A]) < 5000
    assert first["sources"][B] == "short" and again["sources"][A] == long
    assert [c["claim"] for c in again["claims"]] == ["It rose in May"]
    assert verdict.supported == (True, True, False) and verdict.admits_gap


def test_passages_keep_the_start_and_the_best_parts():
    text = "TITLE " + "a b c d " * 500 + "retention is ninety days " + "x y z " * 500
    cut = passages(text, ["Retention is ninety days"])
    assert cut.startswith("TITLE") and "retention is ninety days" in cut and "[...]" in cut
    assert len(cut) < 2200 and passages("short", ["x"]) == "short"


def test_one_call_per_fact_when_asked():
    model = FakeModel(
        {"reason": "", "aligned": "no"},
        {"verdicts": [True]},
        {"verdicts": [False]},
        {"supported": [], "admits_gap": True},
    )
    verdict = Judge(model, "j", {"correctness": "c", "fact": "f"}, facts_together=False).score(
        question(), "nothing", {}
    )
    assert verdict.facts == (True, False) and verdict.admits_gap and not verdict.correct


def test_a_wrong_number_of_verdicts_is_a_failure_not_a_score():
    model = FakeModel({"reason": "", "aligned": "yes", "covered": [True]})
    with pytest.raises(CallFailure):
        Judge(model, "j", {"correctness": "c", "fact": "f"}).score(question(), "x", {})


def test_payload_text_cannot_break_the_prompt_format():
    model = FakeModel(
        {"reason": "", "aligned": "yes", "covered": [True, True]}, {"supported": [], "admits_gap": False}
    )
    Judge(model, "j", {"correctness": ERB_CORRECTNESS, "fact": ERB_FACT}).score(
        question(), "braces {query} and {0}", {}
    )
    assert "braces {query} and {0}" in model.asked[0][0]
    assert json.dumps(model.asked)


def test_the_judge_check_counts_wrong_answers_it_accepts():
    class Lenient:
        def ask(self, prompt, system, schema, model, server=None):
            data = json.loads(prompt)
            same = data["candidate_answer"] == data["reference_answer"]
            changed = data["candidate_answer"].startswith("The limit") and not same
            return Reply({"reason": "", "aligned": "yes" if same or changed else "no"}, cost_usd=0.01)

    qs = [question(n, (f"doc{n}",)) for n in range(4)] + [question(9, (), answerable=False)]
    found = check_judge(Judge(Lenient(), "j", {"correctness": "c", "fact": "f"}), qs)
    assert found["right_answers"] == {"cases": 4, "accepted": 4}
    assert found["changed_number"] == {"cases": 4, "accepted": 4}
    assert found["no_answer"] == {"cases": 4, "accepted": 0}


def test_changing_a_number_changes_only_the_first_one():
    assert change_number("From 10 MiB to 50 MiB") == "From 27 MiB to 50 MiB"
    assert change_number("no numbers") is None
