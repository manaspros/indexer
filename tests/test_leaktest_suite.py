"""The suite is itself under test: a correct product passes and every planted bug is caught."""
from __future__ import annotations

import json
import time
from functools import cache

import pytest

from indexer.leaktest.__main__ import main
from indexer.leaktest.generator import generate
from indexer.leaktest.reference import BUGS, ReferenceTarget
from indexer.leaktest.report import as_json, as_text, leak_statement, verdict
from indexer.leaktest.run import Category, Finding, Run, Session, without
from indexer.leaktest.suite import CATEGORIES, run_suite
from indexer.leaktest.target import NotSupported, Response
from indexer.leaktest.twins import _without_id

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
    "names_hidden_places": "direct access",
    "hidden_next_page": "side channels",
    "keeps_unknown_teams": "failures",
    "open_until_checked": "failures",
    "exclusion_by_id": "agent grants",
    "reconnect_rejoins": "identity confusion",
    "hidden_thread_title": "side channels",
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


class RefusesEvents(ReferenceTarget):
    inject_fault = None

    def apply(self, event):
        raise NotSupported("read only")


def test_a_target_that_refuses_every_event_does_not_pass():
    found = run(RefusesEvents, "revocation", "failures", "usefulness")
    assert found["revocation"].status != "passed" and found["failures"].status != "passed"
    assert verdict(list(found.values())) == "partly tested"


class Late(ReferenceTarget):
    """Correct, but applies each event a moment after it was delivered."""

    def __init__(self):
        super().__init__()
        self.waiting = []

    def _catch_up(self, everything=False):
        while self.waiting and (everything or self.waiting[0][0] <= time.perf_counter()):
            super().apply(self.waiting.pop(0)[1])

    def apply(self, event):
        self.waiting.append((time.perf_counter() + 0.01, event))

    def inject_fault(self, fault, event=None):
        self._catch_up(everything=True)
        super().inject_fault(fault, event)


def _catching_up(route):
    def ask(self, *arguments):
        self._catch_up()
        return getattr(ReferenceTarget, route)(self, *arguments)
    return ask


for _route in ("query", "fetch", "links", "history", "next_page", "sync_status"):
    setattr(Late, _route, _catching_up(_route))


def test_a_late_target_passes_only_when_given_time_to_settle():
    def result(settle):
        return {c.name: c.findings[:3] for c in run_suite(
            Late, 0, "tiny", ["side channels", "revocation", "failures"], 0.1, settle, org()) if c.findings}

    assert result(0.03) == {}
    assert "revocation" in result(0.0)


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


def test_callers_without_any_access_are_counted_apart():
    category = Category("x", probes=9, scenarios={("a",)}, scenarios_without_access={("b",), ("c",)})
    assert "0 leaks in 1 distinct" in leak_statement(category)
    assert "2 more by callers with no access" in leak_statement(category)


def test_a_question_echoed_in_json_is_not_a_finding():
    asked = '{"query": "cnrabc"}'
    assert "cnrabc" not in without(json.dumps({"text": f"No results for {asked}"}), asked)
    assert without("some text", " ") == "some text"


def test_a_label_with_the_name_of_a_hidden_channel_is_no_leak():
    """Seed 0's small company labels readable issues with the names of private channels."""
    target, small = ReferenceTarget(), generate(0, "small")
    target.load(small)
    session = Session(Run(ReferenceTarget, small, small), Category("x"), target, small.start)
    for issue in [r for r in small.start.records.values() if r.item.properties.get("labels")][:40]:
        for person in small.people:
            session.probe("fetch", person, issue.item.id)
    assert session.category.probes and session.category.findings == []


def test_only_whole_ids_are_masked():
    response = Response(error="no T1.", raw="at 2026-01-01T10:00 in T1")
    masked = _without_id(response, "T1")
    assert "T10:00" in masked.raw and not masked.raw.endswith("T1") and "T1" not in masked.error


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
