"""The runner against a real MCP server over HTTP that serves a fake corpus, with a fake model."""

import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import uvicorn
from evals_fakes import docs, question
from mcp.server.mcpserver import Context, MCPServer

from indexer.evals.__main__ import run_to_the_end
from indexer.evals.access import Case, build_overlay, cases_for
from indexer.evals.arms import ARMS, Arm, variant
from indexer.evals.claude import CallFailure, LimitReached, Reply, SetupFailure, ToolCall
from indexer.evals.compare import compare
from indexer.evals.datasets import Dataset, DatasetError, item_id
from indexer.evals.mcp_client import as_queries, caller, ranking, read_text, wait_until_ready
from indexer.evals.report import markdown, summarise
from indexer.evals.runner import Leaks, RunError, Runner, Settings, choose_questions

DOCS = docs()
QUESTIONS = [question(0, ("doc1", "doc2")), question(1, ("doc7",)), question(2, (), "info_not_found", False)]
DATASET = Dataset(
    "fake", QUESTIONS, DOCS, frozenset({"q0", "q1", "q2"}), frozenset(), {"correctness": "c", "fact": "f"}
)
OVERLAY = build_overlay(DOCS, QUESTIONS, max_share=0.05)
REF = {d.id: item_id(d.source, d.id) for d in DOCS}
DOC = {REF[d.id]: d for d in DOCS}
CASES = cases_for(QUESTIONS, OVERLAY, (0.5, 1.0))


@pytest.fixture(autouse=True)
def quick_intervals(monkeypatch):
    monkeypatch.setattr("indexer.evals.stats.DRAWS", 1000)


@pytest.fixture(scope="module")
def server():
    """Ranks readable documents, gold first. The token is the case key; a leading "!" turns access off."""
    app = MCPServer("fake")

    def visible(ctx):
        key = ctx.headers["authorization"].removeprefix("Bearer ")
        case = Case.parse(key.removeprefix("!"))
        allowed = OVERLAY.containers if key.startswith("!") else OVERLAY.readable(case)
        gold = OVERLAY.gold[case.question]
        return sorted(
            (d for d in DOCS if OVERLAY.container_of[d.id] in allowed), key=lambda d: (d.id not in gold, d.id)
        )

    @app.tool()
    def search_context(ctx: Context, queries: list[str], limit: int = 10, offset: int = 0) -> dict:
        found = visible(ctx)
        more = offset + limit
        return {
            "results": [{"ref": REF[d.id], "text": d.body} for d in found[offset:more]],
            "next_offset": more if more < len(found) else None,
        }

    @app.tool()
    def read_source(ctx: Context, ref: str, lines: int = 100) -> dict:
        doc = next(d for d in visible(ctx) if REF[d.id] == ref)
        return {"parts": [{"title": doc.title, "updated": "2026", "text": doc.body}]}

    config = uvicorn.Config(
        app.streamable_http_app(stateless_http=True, json_response=True), port=0, log_level="error"
    )
    running = uvicorn.Server(config)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    while not running.started:
        thread.join(0.02)
    port = running.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}/mcp"
    running.should_exit = True
    thread.join(5)


class FakeModel:
    """Answers through the real tools, judges everything as right. `fail` maps a call number to an error."""

    def __init__(self, fail=None):
        self.fail, self.answers, self.judged, self.lock = dict(fail or {}), 0, 0, threading.Lock()

    def ask(self, prompt, system, schema, model, server=None):
        fields = schema["properties"]
        if "aligned" in fields:
            self.judged += 1
            facts = json.loads(prompt).get("required_subfacts", [])
            covered = {"covered": [True] * len(facts)} if facts else {}
            return Reply({"aligned": "yes", "reason": "same", **covered}, cost_usd=0.02)
        if "supported" in fields:
            return Reply({"supported": [True] * len(json.loads(prompt)["claims"]), "admits_gap": False})
        with self.lock:
            self.answers += 1
            error = self.fail.get(self.answers)
        if error:
            raise error
        calls = ()
        refs = [r for r in REF.values() if r in prompt][:1]
        if server:
            page = caller(server.url, server.token)("search_context", {"queries": ["x"]})
            refs = [page["results"][0]["ref"]]
            calls = (
                ToolCall("search_context", {"queries": ["x"]}, json.dumps(page), False),
                ToolCall("read_source", {"ref": refs[0]}, "text", False),
            )
        return Reply(
            {"answer": f"It is so [{refs[0]}].", "refs": refs, "not_found": False},
            calls,
            {"input": 10, "output": 5},
            0.10,
            2,
            1.5,
            0.5,
        )


def runner(server, out, model, prefix="", sleep=lambda s: None, **settings):
    served = []

    @contextmanager
    def serve(arm, cases):
        served.append((arm.name, len(cases)))
        yield SimpleNamespace(
            url=server, token=lambda case: prefix + case.key, terms_text=lambda case: "TERMS"
        )

    made = Runner(DATASET, OVERLAY, out, serve, model, Settings("m", "j", **settings), sleep=sleep)
    return made, served


def test_sealed_questions_need_an_explicit_flag():
    sealed = Dataset("d", QUESTIONS, DOCS, frozenset({"q0"}), frozenset({"q1", "q2"}), {})
    with pytest.raises(RunError, match="--unseal"):
        choose_questions(sealed, "sealed", 1)
    assert {q.id for q in choose_questions(sealed, "sealed", None, unseal=True)} == {"q1", "q2"}
    assert [q.id for q in choose_questions(sealed, "dev", None)] == ["q0"]


def test_a_smaller_run_is_part_of_a_larger_one():
    many = Dataset(
        "d", [question(n) for n in range(30)], DOCS, frozenset(f"q{n}" for n in range(30)), frozenset(), {}
    )
    assert choose_questions(many, "dev", 5) == choose_questions(many, "dev", 20)[:5]


def test_a_full_run_scores_every_case_and_writes_both_reports(server, tmp_path):
    made, served = runner(server, tmp_path, FakeModel())
    arms = [ARMS["bm25"], ARMS["oneshot"], ARMS["agent"]]
    assert made.run(arms, CASES) == {"done": 3 * len(CASES), "failed": 0, "skipped": 0}
    run = summarise(tmp_path, DATASET, "test")
    agent = run["arms"]["agent"]
    assert agent["quality"]["score"]["mean"] == 1 and agent["quality"]["score"]["questions"] == 3
    assert agent["missing"] == 0 and agent["leaks"] == {
        "cases_checked": 8,
        "cases_with_leaks": 0,
        "withheld_cases": 2,
        "withheld_text_checked": 2,
    }
    assert agent["quality"]["recall_shown"]["mean"] == 1 and agent["quality"]["recall_cited"]["mean"] == 0.75
    assert agent["per_question"]["cost_usd"] == pytest.approx(0.10)
    assert agent["withheld"]["cases"] == 2 and agent["withheld"]["no_evidence_left"]["cases"] == 1
    assert agent["abstention"]["refused_unanswerable"] == {"cases": 2, "refused": 0}
    assert run["arms"]["bm25"]["quality"]["recall@10"]["mean"] == 1
    assert list(run["differences"]) == ["agent - oneshot"]
    assert run["differences"]["agent - oneshot"]["diff"] == 0
    text = markdown(run)
    assert "No leaks in 24 checked cases" in text and "Cost against quality" in text
    json.dumps(run)
    assert "It is so" not in json.dumps(run) + text and "What are the limits" not in json.dumps(run) + text
    assert served == [("bm25", 8), ("oneshot", 8), ("agent", 8)]


def test_resuming_repeats_nothing_that_is_finished(server, tmp_path):
    runner(server, tmp_path, FakeModel())[0].run([ARMS["agent"]], CASES[:3])
    model = FakeModel()
    made, served = runner(server, tmp_path, model)
    assert made.run([ARMS["agent"]], CASES[:5])["done"] == 5
    assert model.answers == 2 and served == [("agent", 2)]


def test_a_missing_tool_connection_is_retried_and_never_scored(server, tmp_path):
    waits = []
    model = FakeModel({1: SetupFailure("no tools"), 2: SetupFailure("no tools")})
    made, _ = runner(server, tmp_path, model, sleep=waits.append, workers=1)
    assert made.run([ARMS["agent"]], CASES[:1])["done"] == 1 and len(waits) == 2

    broken = FakeModel(dict.fromkeys(range(1, 4), SetupFailure("no tools")))
    made, _ = runner(server, tmp_path / "b", broken, workers=1)
    assert made.run([ARMS["agent"]], CASES[:2]) == {"done": 1, "failed": 1, "skipped": 0}
    run = summarise(tmp_path / "b", DATASET, "t")
    assert run["arms"]["agent"]["missing"] == 1 and run["arms"]["agent"]["quality"]["score"]["mean"] == 1
    assert "Incomplete" in markdown(run) and run["failed_attempts"] == 1
    made, _ = runner(server, tmp_path / "b", FakeModel())
    assert made.run([ARMS["agent"]], CASES[:2]) == {"done": 2, "failed": 0, "skipped": 0}


def test_a_failed_verdict_keeps_the_paid_answer(server, tmp_path):
    model = FakeModel()
    working, model.ask = (
        model.ask,
        lambda p, s, schema, m, server=None: (
            (_ for _ in ()).throw(CallFailure("judge down"))
            if "aligned" in schema["properties"]
            else working(p, s, schema, m, server)
        ),
    )
    made, _ = runner(server, tmp_path, model)
    assert made.run([ARMS["agent"]], CASES[:1])["failed"] == 1
    again = FakeModel()
    assert runner(server, tmp_path, again)[0].run([ARMS["agent"]], CASES[:1])["done"] == 1
    assert again.answers == 0 and again.judged == 1


def test_stops_at_the_usage_limit_or_the_budget(server, tmp_path):
    made, _ = runner(server, tmp_path / "a", FakeModel({2: LimitReached("later")}), workers=1)
    assert made.run([ARMS["agent"], ARMS["oneshot"]], CASES[:4]) == {"done": 1, "failed": 0, "skipped": 7}
    made, _ = runner(server, tmp_path / "b", FakeModel(), workers=1, max_cost_usd=0.2)
    assert made.run([ARMS["agent"]], CASES[:4]) == {"done": 2, "failed": 0, "skipped": 2}


def test_refuses_to_mix_two_different_runs(server, tmp_path):
    runner(server, tmp_path, FakeModel())[0].run([ARMS["bm25"]], CASES[:1])
    made = Runner(DATASET, OVERLAY, tmp_path, None, FakeModel(), Settings("other", "j"))
    with pytest.raises(RunError, match="model"):
        made.run([ARMS["bm25"]], CASES[:1])
    changed, _ = runner(server, tmp_path, FakeModel())
    with pytest.raises(RunError, match="bm25"):
        changed.run([Arm("bm25", "retrieve", reranker="x")], CASES[:1])


def test_refuses_a_run_folder_inside_a_repository(server, tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(RunError, match="repository"):
        runner(server, tmp_path / "runs" / "x", FakeModel())[0].run([ARMS["bm25"]], CASES[:1])


def test_a_leaking_server_is_caught_and_the_report_leads_with_it(server, tmp_path):
    made, _ = runner(server, tmp_path, FakeModel(), prefix="!")
    withheld = [c for c in CASES if c.withheld]
    made.run([ARMS["agent"], ARMS["bm25"]], withheld)
    run = summarise(tmp_path, DATASET, "t")
    assert run["arms"]["agent"]["leaks"]["cases_with_leaks"] == len(withheld)
    assert run["arms"]["bm25"]["leaks"]["cases_with_leaks"] == len(withheld)
    assert "leaked forbidden content" in markdown(run).split("\n\n")[1]


def test_leaked_text_is_found_without_a_ref():
    case = Case("q1", 0.5, True)
    leaks = Leaks(DATASET, OVERLAY, [case])
    assert OVERLAY.withheld["q1"] == "doc7"
    assert leaks.find(case, "Q", "nothing here", "nothing") == []
    assert leaks.find(case, "Q", "it is LIMIT-0007.", "") == ["text of the withheld document in a tool reply"]
    assert leaks.find(case, "Q", "", "it is LIMIT-0007") == ["text of the withheld document in the answer"]
    assert leaks.find(case, "about LIMIT-0007?", "it is LIMIT-0007", "") == []


def test_long_questions_are_split_into_the_queries_a_search_accepts():
    text = " ".join(f"word{n}" for n in range(150))
    pieces = as_queries(text)
    assert 1 < len(pieces) <= 3 and all(len(p) <= 500 for p in pieces) and " ".join(pieces) == text
    assert as_queries("short question") == ["short question"]
    assert all(len(p) <= 500 for p in as_queries("x" * 4000))


def test_readiness_needs_every_tool_and_ranking_pages(server):
    wait_until_ready(server, "q0@1", ("search_context", "read_source"), seconds=30)
    with pytest.raises(SetupFailure, match="get_entity"):
        wait_until_ready(server, "q0@1", ("get_entity",), seconds=1)
    refs = ranking(caller(server, "q0@1"), "limits", 60)
    assert len(refs) == len(set(refs)) == 60 and {DOC[r].id for r in refs[:2]} == {"doc1", "doc2"}


def reply_with(output, name="search_context"):
    return Reply({"answer": "x", "refs": [], "not_found": False}, (ToolCall(name, {}, output, False),))


class Scripted(FakeModel):
    """Answers with a fixed reply or error."""

    def __init__(self, reply):
        super().__init__()
        self.reply = reply

    def ask(self, prompt, system, schema, model, server=None):
        if "not_found" not in schema["properties"]:
            return super().ask(prompt, system, schema, model, server)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_a_search_part_that_failed_is_not_scored_as_that_arm(server, tmp_path):
    page = json.dumps({"results": [], "degraded": ["dense", "reranker"]})
    arms = [ARMS["agent"], ARMS["agent+rerank"], ARMS["agent+dense"]]
    made, _ = runner(server, tmp_path, Scripted(reply_with(page)))
    assert made.run(arms, CASES[:1]) == {"done": 1, "failed": 2, "skipped": 0}
    assert (tmp_path / "agent").exists() and not (tmp_path / "agent+rerank").exists()


def test_a_leak_counts_even_if_judging_or_the_session_failed(server, tmp_path):
    case = next(c for c in CASES if c.withheld and c.question == "q1")
    unjudged = Scripted(reply_with(f"see {REF['doc7']}"))
    unjudged._ask = unjudged.ask

    def no_judge(prompt, system, schema, model, server=None):
        if "aligned" in schema["properties"]:
            raise CallFailure("judge down")
        return unjudged._ask(prompt, system, schema, model, server)

    unjudged.ask = no_judge
    broken = CallFailure("no result")
    broken.calls = (ToolCall("search_context", {}, f"see {REF['doc7']}", False),)
    for name, model in (("a", unjudged), ("b", Scripted(broken))):
        made, _ = runner(server, tmp_path / name, model)
        assert made.run([ARMS["agent"]], [case])["failed"] == 1
        run = summarise(tmp_path / name, DATASET, "t")
        assert run["arms"]["agent"]["leaks"]["cases_with_leaks"] == 1, name
        assert "leaked forbidden content" in markdown(run)


def test_leaked_text_is_found_inside_json_replies():
    case = Case("q1", 0.5, True)
    leaks = Leaks(DATASET, OVERLAY, [case])
    for text in ("a\nLIMIT-0007", "1\tLIMIT-0007", 'say "LIMIT-0007"'):
        for reply in (json.dumps({"parts": [{"text": text}]}), json.dumps({"t": text}) + " (cut"):
            assert leaks.find(case, "Q", reply, "") == ["text of the withheld document in a tool reply"]
    assert leaks.checks_text(case) and not leaks.checks_text(Case("q1", 0.5))


def test_one_search_arms_check_the_snippets_too(tmp_path, monkeypatch):
    page = {"results": [{"ref": REF["doc1"], "text": "LIMIT-0007"}], "next_offset": None}
    monkeypatch.setattr("indexer.evals.runner.caller", lambda url, token: lambda name, args: page)
    made, _ = runner("", tmp_path, FakeModel())
    made.run([ARMS["bm25"]], [Case("q1", 0.5, True)])
    assert summarise(tmp_path, DATASET, "t")["arms"]["bm25"]["leaks"]["cases_with_leaks"] == 1


def test_one_shot_reports_only_the_depth_it_fetched(server, tmp_path):
    runner(server, tmp_path, FakeModel())[0].run([ARMS["oneshot"]], CASES[:1])
    quality = summarise(tmp_path, DATASET, "t")["arms"]["oneshot"]["quality"]
    assert "recall@20" in quality and "recall@50" not in quality


def test_failed_calls_count_towards_the_budget(server, tmp_path):
    error = CallFailure("no result")
    error.cost_usd = 0.3
    made, _ = runner(server, tmp_path, Scripted(error), workers=1, max_cost_usd=0.5)
    assert made.run([ARMS["agent"]], CASES[:4]) == {"done": 0, "failed": 2, "skipped": 2}


def test_a_handful_of_questions_decides_nothing(server, tmp_path):
    runner(server, tmp_path, FakeModel())[0].run([ARMS["agent"], ARMS["oneshot"]], CASES)
    run = summarise(tmp_path, DATASET, "t")
    run["differences"]["agent - oneshot"] |= {"low": 1.0, "high": 1.0, "diff": 1.0}
    assert "too few questions" in markdown(run) and "| better |" not in markdown(run)


def test_an_arm_can_set_search_settings():
    arm = variant("agent+wide=agent,candidates=400,fusion=weighted,dense_weight=0.3")
    assert (arm.name, arm.mode) == ("agent+wide", "agent")
    assert arm.search == {"candidates": 400, "fusion": "weighted", "dense_weight": 0.3}
    assert Arm(**json.loads(json.dumps(arm.to_json()))) == arm
    for bad in ("agent=agent,candidates=4", "x=nothing,candidates=4", "x=agent", "../x=agent,candidates=4"):
        with pytest.raises(ValueError):
            variant(bad)


def test_two_versions_are_compared_on_the_same_cases(server, tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    runner(server, old, FakeModel())[0].run([ARMS["agent"], ARMS["bm25"]], CASES)
    runner(server, new, FakeModel())[0].run([ARMS["agent"]], CASES[:4])
    assert "same product code" in compare(old, new)
    manifest = json.loads((new / "manifest.json").read_text())
    (new / "manifest.json").write_text(json.dumps(manifest | {"code": "other"}))
    text = compare(old, new)
    assert "same product code" not in text and "## agent" in text and "## bm25" not in text
    assert "| score | 100.0 | 100.0 | 0.0 (" in text and "left out: 4" in text
    assert "before, 0 after" in text and "It is so" not in text
    (new / "manifest.json").write_text(json.dumps(manifest | {"judge": "another"}))
    with pytest.raises(DatasetError, match="judge"):
        compare(old, new)


def test_replies_may_leave_out_empty_fields():
    assert ranking(lambda name, arguments: {}, "q", 5) == []
    assert ranking(lambda name, arguments: {"results": [{"ref": "a"}]}, "q", 5) == ["a"]
    assert read_text(lambda name, arguments: {"parts": [{"text": "body"}]}, "a").endswith("body")


def test_a_run_waits_for_the_usage_limit_and_then_finishes(server, tmp_path):
    limit = LimitReached("hit your limit")
    limit.resets_at = 1000.0
    made, _ = runner(server, tmp_path, FakeModel({2: limit}), workers=1)
    slept = []
    counts = run_to_the_end(made, [ARMS["agent"]], CASES[:3], True, slept.append, lambda: 400.0)
    assert counts == {"done": 3, "failed": 0, "skipped": 0} and slept == [660.0]
    run = summarise(tmp_path, DATASET, "t")
    assert run["failed_attempts"] == 0 and run["arms"]["agent"]["quality"]["score"]["mean"] == 1


def test_sealed_questions_open_once_per_code_and_arm(server, tmp_path):
    ledger = tmp_path / "ledger.jsonl"

    def sealed(folder, reopen=False, ledger=ledger):
        made, _ = runner(server, tmp_path / folder, FakeModel())
        made._split, made._ledger, made._reopen = "sealed", ledger, reopen
        return made.run([ARMS["bm25"]], CASES[:2])

    with pytest.raises(RunError, match="ledger"):
        sealed("none", ledger=None)
    assert sealed("a")["done"] == 2 and sealed("a")["done"] == 2  # the second resumes the first
    with pytest.raises(RunError, match="already saw the sealed"):
        sealed("b")
    sealed("b", reopen=True)
    entries = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert [e["reopened"] for e in entries] == [False, True]
    assert {e["arm"] for e in entries} == {"bm25"} and all(e["code"] and e["commit"] for e in entries)
    assert "q0" not in ledger.read_text()
