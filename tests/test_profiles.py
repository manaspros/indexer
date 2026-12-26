import json
import runpy
from pathlib import Path

import pytest

from indexer import profiles
from indexer.profiles import describe, estimate, profile_names

ROOT = Path(__file__).parents[1]


def run_file(folder, name="r1", **changes):
    arm = {
        "config": {
            "mode": "agent",
            "embedder": None,
            "reranker": None,
            "extra_tools": False,
            "terms": "none",
        },
        "quality": {"score": {"mean": 0.42, "low": 0.35, "high": 0.49, "questions": 150}},
        "missing": 0,
        "leaks": {"cases_with_leaks": 0},
    } | changes.pop("arm", {})
    run = {
        "format": 1,
        "id": name,
        "dataset": "d",
        "split": "dev",
        "model": "claude-sonnet-5-6",
        "arms": {"agent": arm},
    } | changes
    (folder / f"{name}.json").write_text(json.dumps(run))


def test_costs_equal_the_researched_model():
    research = runpy.run_path(str(ROOT / "docs/research/cost_model.py"))
    assert research["PRICE"] == profiles.PRICE and research["LLM"] == profiles.LLM
    assert research["AS_OF"] == profiles.AS_OF
    assert [p.name for p in research["PROFILES"]] == profile_names()
    for theirs, ours in zip(research["PROFILES"], profiles.PROFILES, strict=True):
        for people in (50, 200, 2000):
            assert profiles.tco(ours, people, profiles.Assume()) == research["tco"](
                theirs, people, research["Assume"]()
            )


def test_an_estimate_has_a_range_and_splits_the_bill():
    e = estimate("balanced", 200)
    for r in (e.backfill, e.per_question, e.per_month):
        assert 0 < r.low < r.value < r.high
    assert e.ours_per_month + e.callers_per_month == pytest.approx(e.per_month.value)
    assert e == estimate("balanced", 200)
    assert estimate("balanced", 2000).per_month.value > e.per_month.value


def test_quality_is_not_measured_without_a_run(tmp_path):
    for name in profile_names():
        e = estimate(name, 200, tmp_path, draws=10)
        assert e.quality == () and "Answer quality: not measured" in describe(e)


def test_quality_comes_from_a_run_of_the_same_parts(tmp_path):
    run_file(tmp_path)
    text = describe(estimate("lexical-only", 200, tmp_path, draws=10))
    assert "42.0 of 100 (95% interval 35.0 to 49.0) on 150 dev questions" in text and "run r1" in text
    assert "not measured" in describe(estimate("balanced", 200, tmp_path, draws=10))


@pytest.mark.parametrize(
    "arm",
    [
        {"missing": 3},
        {"leaks": {"cases_with_leaks": 1}},
        {"quality": {}},
        {
            "config": {
                "mode": "agent",
                "embedder": "x",
                "reranker": None,
                "extra_tools": False,
                "terms": "none",
            }
        },
        {
            "config": {
                "mode": "oneshot",
                "embedder": None,
                "reranker": None,
                "extra_tools": False,
                "terms": "none",
            }
        },
    ],
)
def test_incomplete_leaking_or_different_arms_do_not_count(tmp_path, arm):
    run_file(tmp_path, arm=arm)
    assert estimate("lexical-only", 200, tmp_path, draws=10).quality == ()


def test_a_run_that_leaked_anywhere_or_is_tiny_does_not_count(tmp_path):
    run_file(tmp_path)
    path = tmp_path / "r1.json"
    run = json.loads(path.read_text())
    run["arms"]["other"] = {**run["arms"]["agent"], "leaks": {"cases_with_leaks": 1}}
    path.write_text(json.dumps(run))
    assert estimate("lexical-only", 200, tmp_path, draws=10).quality == ()
    run_file(tmp_path, arm={"quality": {"score": {"mean": 1, "low": 1, "high": 1, "questions": 5}}})
    assert estimate("lexical-only", 200, tmp_path, draws=10).quality == ()


def test_a_damaged_run_file_is_skipped(tmp_path):
    (tmp_path / "bad.json").write_text("{")
    run_file(tmp_path, "old", format=0)
    run_file(tmp_path, "good")
    assert [q.run for q in estimate("lexical-only", 200, tmp_path, draws=10).quality] == ["good"]


def test_bad_input_says_what_is_allowed():
    with pytest.raises(ValueError, match="balanced"):
        estimate("best", 200)
    with pytest.raises(ValueError):
        estimate("balanced", 0)
