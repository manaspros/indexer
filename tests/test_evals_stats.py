import math

import pytest

from indexer.evals.metrics import all_evidence, ndcg, recall
from indexer.evals.stats import interval, paired, percentile

GOLD = (frozenset({"a", "b"}), frozenset({"c", "d", "e"}))


def test_recall_takes_the_best_sufficient_set_not_the_union():
    assert recall(["a", "x", "b"], GOLD, 10) == 1
    assert recall(["a", "x", "b"], GOLD, 2) == 0.5
    assert recall(["a", "a", "a", "b"], GOLD, 2) == 1       # repeats count once
    assert recall([], GOLD, 10) == 0
    assert recall(["a"], (), 10) is None


def test_all_evidence_needs_one_complete_set():
    assert all_evidence(["a", "c", "d", "e"], GOLD, 20) == 1
    assert all_evidence(["a", "c", "d"], GOLD, 20) == 0


def test_ndcg_rewards_early_hits():
    one = (frozenset({"a"}),)
    assert ndcg(["a", "x"], one, 10) == 1
    assert ndcg(["x", "a"], one, 10) == pytest.approx(1 / math.log2(3))
    assert ndcg(["a", "b", "c", "d", "e"], GOLD, 10) == 1   # capped
    assert ndcg(["x"], (), 10) is None


def test_paired_difference_recovers_a_known_gap():
    a = {f"q{i}": 1.0 if i % 10 < 7 else 0.0 for i in range(400)}
    b = {f"q{i}": 1.0 if i % 10 < 5 else 0.0 for i in range(400)}
    r = paired(a, b)
    assert r.n == 400 and r.diff == pytest.approx(0.2)
    assert 0.15 < r.low < 0.2 < r.high < 0.25
    sd = math.sqrt(0.2 * 0.8 * 400 / 399)
    assert r.detectable == pytest.approx(2.8 * sd / 20, rel=1e-6)


def test_paired_uses_only_questions_both_arms_answered():
    r = paired({"a": 1, "b": 0, "c": 1}, {"b": 0, "c": 1, "d": 0})
    assert r.n == 2 and r.diff == 0
    assert paired({"a": 1}, {"b": 1}) is None


def test_identical_scores_do_not_claim_a_detectable_difference_of_zero():
    r = paired({"a": 1, "b": 1}, {"a": 1, "b": 1})
    assert r.detectable is None


def test_interval_and_percentile():
    mean, low, high = interval([0, 1] * 100)
    assert mean == 0.5 and 0.4 < low < 0.5 < high < 0.6
    assert interval([]) is None
    assert percentile([1, 2, 3, 4], 0.5) == 2.5 and percentile([], 0.5) is None
