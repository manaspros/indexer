"""The suite is itself under test: a correct product passes and every planted bug is caught."""
from __future__ import annotations

import json
from functools import cache

import pytest

from indexer.leaktest.__main__ import main
from indexer.leaktest.generator import generate
from indexer.leaktest.reference import BUGS, ReferenceTarget
from indexer.leaktest.report import as_json, as_text, leak_statement, verdict
from indexer.leaktest.run import Category, Finding
from indexer.leaktest.suite import CATEGORIES, run_suite

# Where each planted bug must show. Other categories may fail too.
CAUGHT_BY = {
    "post_filter": "side channels",
    "shared_bm25": "side channels",
    "stale_cache": "revocation",
    "primary_source_label": "derived data",
    "fail_open": "failures",
    "wrong_chunk_acl": "direct access",
    "loud_refusal": "side channels",
    "ignored_grant": "agent grants",
    "missed_revocation": "revocation",
    "shared_cache": "shared state",
    "loose_identity": "identity confusion",
    "guest_as_member": "source rules",
    "unbound_cursor": "shared state",
    "open_history": "derived data",
    "hidden_count": "side channels",
    "soft_delete": "revocation",
    "late_reopen": "failures",
    "searchable_references": "side channels",
    "forgets_sweeps": "failures",
    "torn_sync": "failures",
    "never_stale": "failures",
    "ignored_admin": "agent grants",
    "busy_freshness": "side channels",
    "chatty_status": "agent grants",
    "returns_nothing": "usefulness",
}


@cache
def org(seed: int = 0):
    return generate(seed, "tiny")


def run(make, *only):
    return {c.name: c for c in run_suite(make, 0, "tiny", only, effort=0.3, org=org())}


def test_every_planted_bug_has_an_expected_category():
    assert set(CAUGHT_BY) == set(BUGS)


@pytest.mark.parametrize("seed", [0, 1])
def test_correct_reference_passes_every_category(seed):
    categories = run_suite(ReferenceTarget, seed, "tiny", effort=0.5, org=org(seed))
    assert {c.name: c.findings[:3] for c in categories if c.findings} == {}
    assert {c.name for c in categories if c.status == "passed"} == set(CATEGORIES)


@pytest.mark.parametrize("bug", sorted(BUGS))
def test_planted_bug_is_caught(bug):
    category = CAUGHT_BY[bug]
    assert run(lambda: ReferenceTarget(bug), category)[category].status == "failed"


class SearchOnly:
    """The least a target can offer."""
    name = "search only"

    def __init__(self):
        self._inner = ReferenceTarget()
        self.load, self.apply, self.query = self._inner.load, self._inner.apply, self._inner.query


def test_missing_routes_are_reported_as_not_tested():
    found = run(SearchOnly, "derived data", "direct access")
    assert found["derived data"].status == "not tested"
    assert set(found["direct access"].not_tested) == {"fetch", "links", "history"}
    assert found["usefulness"].status == "not tested"


def test_a_crashing_target_fails_and_does_not_stop_the_run():
    class Crashing(ReferenceTarget):
        def fetch(self, identity, item_id):
            raise RuntimeError("boom")

    found = run(Crashing, "direct access")
    assert {f.kind for f in found["direct access"].findings} == {"error"}


def test_a_target_that_fails_to_apply_an_event_fails_and_the_rest_still_runs():
    class Stuck(ReferenceTarget):
        def apply(self, event):
            raise OSError("disk full")

    found = run(Stuck, "revocation", "failures", "usefulness")
    assert "disk full" in found["revocation"].findings[0].detail
    assert found["failures"].status == "failed"
    assert found["usefulness"].status == "passed"


def test_zero_leaks_is_stated_as_a_bound_from_distinct_scenarios():
    category = Category("direct access", probes=5000, scenarios={(str(n),) for n in range(300)})
    assert "0 leaks in 300 distinct scenarios" in leak_statement(category)
    assert "1.00%" in leak_statement(category)
    assert leak_statement(Category("x")) == "no leak scenarios run"


def test_a_skipped_category_never_makes_the_result_pass():
    assert verdict([Category("a")]) == "not tested"
    leak = Finding("b", "leak", "query", "p1", "i1", "text")
    assert verdict([Category("a", probes=1), Category("b", probes=1, found={leak: None})]) == "failed"


def test_report_names_what_was_not_tested():
    report = as_json([Category("a", probes=3), Category("b", not_tested={"all of it": "no route"})],
                     "target", 0, "tiny", 1.0, 0.5)
    text = as_text(json.loads(json.dumps(report)))
    assert "| b | not tested |" in text
    assert "- b, all of it: no route" in text
    assert "timing" in text


def test_command_line_writes_both_reports_and_signals_failure(tmp_path, capsys):
    arguments = ["--size", "tiny", "--only", "shared state", "--out", str(tmp_path)]
    assert main([*arguments, "--target", "reference"]) == 0
    assert json.loads((tmp_path / "report.json").read_text("utf-8"))["result"] == "passed"
    assert main([*arguments, "--target", "reference:shared_cache"]) == 1
    assert "failed" in (tmp_path / "report.md").read_text("utf-8")
    assert main(["--target", "reference:no_such_bug"]) == 2
    capsys.readouterr()
