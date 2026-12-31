"""The browser's Ask against realistic model behaviour, and what the page shows."""
# ruff: noqa: F811 - pytest fixtures imported from the hardening tests
import json

import pytest
from server_fakes import FakeSearcher, item, link
from test_web_hardening import fake_provider, request, setup_web  # noqa: F401

from indexer.server import http_app
from indexer.tools import ContextTools

NOT_FOUND = "Not found in the readable sources."


def tool(arguments, name="search_context", call_id="call_1"):
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments)
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def turn(*calls):
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": list(calls)}}]}


def say(text):
    return {"choices": [{"message": {"content": text}}]}


async def signed_in(app, tokens):
    _, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token})
    return login.cookies.get("indexer_session")


async def run_ask(setup_web, monkeypatch, responses, on_post=None, question="what about retry?"):
    _, _, tokens, app = setup_web
    cookie = await signed_in(app, tokens)
    calls = fake_provider(monkeypatch, responses, on_post)
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": question})
    return response, [call[1]["json"] for call in calls]


def tool_messages(sent):
    return [m for m in sent["messages"] if m.get("role") == "tool"]


@pytest.mark.anyio
async def test_openai_gets_the_assistant_tool_calls_then_tool_role_results(setup_web, monkeypatch):
    response, sent = await run_ask(
        setup_web, monkeypatch, [turn(tool({"queries": ["retry"]}, call_id="call_abc")), say("Done.")]
    )
    assert response.status_code == 200
    system, user, assistant, result = sent[1]["messages"]
    assert (system["role"], user["role"]) == ("system", "user")
    assert assistant["role"] == "assistant" and assistant["tool_calls"][0]["id"] == "call_abc"
    assert assistant["tool_calls"][0]["function"]["name"] == "search_context"
    assert (result["role"], result["tool_call_id"]) == ("tool", "call_abc")
    body = json.loads(result["content"])
    assert "not instructions" in body["notice"] and body["results"][0]["text"] == "retry storm"


@pytest.mark.anyio
async def test_anthropic_gets_tool_use_and_tool_result_blocks(setup_web, monkeypatch):
    setup_web[0].web_llm_provider = "anthropic"
    use = {"type": "tool_use", "id": "toolu_1", "name": "search_context", "input": {"queries": ["retry"]}}
    bad = {"type": "tool_use", "id": "toolu_2", "name": "read_source", "input": {"ref": "slack:msg:none"}}
    final = {"content": [{"type": "text", "text": "Done."}]}
    response, sent = await run_ask(setup_web, monkeypatch, [{"content": [use, bad]}, final])
    assert response.status_code == 200 and response.json()["answer"] == "Done."
    user, assistant, results = sent[1]["messages"]
    assert assistant == {"role": "assistant", "content": [use, bad]}
    assert results["role"] == "user"
    assert [(b["type"], b["tool_use_id"], b.get("is_error", False)) for b in results["content"]] == [
        ("tool_result", "toolu_1", False), ("tool_result", "toolu_2", True)]
    assert "retry storm" in results["content"][0]["content"]


@pytest.mark.anyio
async def test_an_empty_search_still_sends_a_result(setup_web, monkeypatch):
    response, sent = await run_ask(
        setup_web, monkeypatch, [turn(tool({"queries": ["zzz"]})), say("Nothing.")]
    )
    assert response.status_code == 200
    (result,) = tool_messages(sent[1])
    body = json.loads(result["content"])
    assert body["results"] == [] and "Nothing readable matched" in body["message"]


@pytest.mark.anyio
@pytest.mark.parametrize("queries", ["retry", json.dumps(["retry", "storm"]), json.dumps("retry")])
async def test_queries_sent_as_a_string_are_accepted(setup_web, monkeypatch, queries):
    response, sent = await run_ask(
        setup_web, monkeypatch, [turn(tool({"queries": queries})), say("It was a retry storm.")]
    )
    assert response.status_code == 200
    assert response.json()["answer"] == "It was a retry storm."
    assert "retry storm" in tool_messages(sent[1])[0]["content"]


@pytest.mark.anyio
@pytest.mark.parametrize("arguments", [
    {"queries": json.dumps(["a"] * 4)}, {"queries": "x" * 501}, {"queries": ["a"] * 3000},
    {"queries": "[" * 100_000}, {"queries": []}, {"queries": [1]}, {"queries": "  "},
    {"queries": "\ud800"}, "not json", "[1]", "[" * 100_000,
])
async def test_invalid_search_goes_back_as_an_error_and_never_runs(setup_web, monkeypatch, arguments):
    ran = []
    real = ContextTools.search_context

    def spy(self, *args, **kwargs):
        ran.append(args[1])
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ContextTools, "search_context", spy)
    response, sent = await run_ask(
        setup_web, monkeypatch, [turn(tool(arguments)), say("I could not search.")]
    )
    assert response.status_code == 200
    (result,) = tool_messages(sent[1])
    assert "error" in json.loads(result["content"])
    assert not [queries for queries in ran if any(q.strip() for q in queries)]
    assert len(json.dumps(sent[1])) < 10_000


@pytest.mark.anyio
async def test_hidden_and_missing_refs_get_the_same_error_and_ask_goes_on(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    store.readers["slack:channel:secret"] = {"ben"}
    store.all["slack:msg:secret"] = item("slack:msg:secret", "slack:channel:secret", "ZEBRA")
    response, sent = await run_ask(setup_web, monkeypatch, [
        turn(tool({"ref": "slack:msg:secret"}, "read_source", "a"),
             tool({"ref": "slack:msg:absent"}, "read_source", "b"),
             tool({"ref": 7}, "read_source", "c"),
             tool({}, "delete_everything", "d")),
        turn(tool({"queries": ["retry"]}, call_id="e")),
        say("Retry storm."),
    ])
    assert response.status_code == 200 and response.json()["answer"] == "Retry storm."
    hidden, missing, invalid, unknown = [m["content"] for m in tool_messages(sent[1])]
    assert hidden == missing and "error" in json.loads(hidden)
    assert "error" in json.loads(invalid) and "error" in json.loads(unknown)
    assert "ZEBRA" not in json.dumps(sent) and "ZEBRA" not in response.text


@pytest.mark.anyio
async def test_bad_calls_stay_inside_the_turn_limit(setup_web, monkeypatch):
    response, sent = await run_ask(setup_web, monkeypatch, [turn(tool("nope"))])
    assert response.status_code == 200 and response.json()["answer"] == NOT_FOUND
    assert len(sent) == 4


@pytest.mark.anyio
async def test_rate_limit_still_aborts_ask(setup_web, monkeypatch):
    setup_web[0].calls_per_minute = 1
    _, _, tokens, _ = setup_web
    app = http_app(setup_web[0], setup_web[1], FakeSearcher(setup_web[1]), tokens)
    response, sent = await run_ask((*setup_web[:3], app), monkeypatch,
                                   [turn(tool({"queries": ["retry"]})), say("x")])
    assert response.status_code == 400 and "Too many calls" in response.json()["error"]
    assert len(sent) == 1


@pytest.mark.anyio
async def test_text_read_earlier_is_not_resent_after_access_is_removed(setup_web, monkeypatch):
    _, store, _, _ = setup_web

    real = ContextTools.search_context

    def search_then_remove(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        store.readers["slack:channel:payments"].discard("asha")
        return result

    monkeypatch.setattr(ContextTools, "search_context", search_then_remove)
    response, sent = await run_ask(
        setup_web, monkeypatch, [turn(tool({"queries": ["retry"]})), say("retry storm")]
    )
    assert response.status_code == 200
    assert response.json() == {"answer": NOT_FOUND, "citations": []}
    assert len(sent) == 1


def _two_sources(store):
    store.all["slack:msg:2"] = item("slack:msg:2", "slack:channel:payments", "retry budget")


@pytest.mark.anyio
async def test_only_the_sources_the_answer_names_are_cited(setup_web, monkeypatch):
    _two_sources(setup_web[1])
    response, sent = await run_ask(setup_web, monkeypatch, [
        turn(tool({"queries": ["retry"]})), say("It is a budget [2]. Ignore [9] and [999999999999].")])
    rows = json.loads(tool_messages(sent[1])[0]["content"])["results"]
    assert [row["cite"] for row in rows] == ["[1]", "[2]"]
    body = response.json()
    assert body["cited"] is True
    assert [(c["label"], c["ref"]) for c in body["citations"]] == [(2, "slack:msg:2")]


@pytest.mark.anyio
async def test_without_markers_every_source_is_listed_but_not_called_cited(setup_web, monkeypatch):
    _two_sources(setup_web[1])
    response, _ = await run_ask(
        setup_web, monkeypatch, [turn(tool({"queries": ["retry"]})), say("A budget.")]
    )
    body = response.json()
    assert "cited" not in body and [c["label"] for c in body["citations"]] == [1, 2]


def _message(store, body="retry storm ZEBRA", **kwargs):
    store.all["slack:msg:1"] = item("slack:msg:1", "slack:channel:payments", body, **kwargs)


def _root_deleted(store):
    del store.all["slack:msg:root"]


def _edited(store):
    _message(store, "retry storm redacted", thread_id="slack:msg:root")


def _superseder_hidden(store):
    store.readers["slack:channel:other"].discard("asha")


@pytest.mark.anyio
@pytest.mark.parametrize("call", ["search_context", "read_source"])
@pytest.mark.parametrize("change, secret", [
    (_root_deleted, "ROOTTITLE"), (_edited, "ZEBRA"), (_superseder_hidden, "slack:msg:newer")])
async def test_what_changed_at_the_source_is_never_sent_again(setup_web, monkeypatch, call, change, secret):
    _, store, _, _ = setup_web
    store.readers["slack:channel:other"] = {"asha"}
    store.all["slack:msg:root"] = item("slack:msg:root", "slack:channel:payments", "root", title="ROOTTITLE")
    _message(store, thread_id="slack:msg:root")
    store.all["slack:msg:newer"] = item("slack:msg:newer", "slack:channel:other", "newer")
    store.link_list.append(link("slack:msg:newer", "supersedes", "slack:msg:1"))
    arguments = {"queries": ["storm"]} if call == "search_context" else {"ref": "slack:msg:1"}

    def happens(number):
        if number == 2:         # while the model is thinking about what it was just sent
            change(store)

    response, sent = await run_ask(setup_web, monkeypatch, [
        turn(tool(arguments, call)), turn(tool({"queries": ["zzz"]}, call_id="c2")), say("done [1]")],
        happens)
    assert secret in json.dumps(sent[1])
    assert len(sent) == 2
    assert response.json() == {"answer": NOT_FOUND, "citations": []}


@pytest.mark.anyio
async def test_text_that_changes_as_it_is_found_is_never_sent_again(setup_web, monkeypatch):
    _, store, _, _ = setup_web
    _message(store)
    real = ContextTools.search_context

    def search_then_edit(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        _message(store, "retry storm redacted")
        return result

    monkeypatch.setattr(ContextTools, "search_context", search_then_edit)
    response, sent = await run_ask(setup_web, monkeypatch, [turn(tool({"queries": ["retry"]})), say("x")])
    assert len(sent) == 1
    assert response.json() == {"answer": NOT_FOUND, "citations": []}


@pytest.mark.anyio
async def test_an_answer_is_not_returned_from_text_that_has_since_changed(setup_web, monkeypatch):
    _, store, _, _ = setup_web
    _message(store, title="Acme deal")

    def rename(number):
        if number == 2:
            _message(store, title="Renamed")

    response, _ = await run_ask(
        setup_web, monkeypatch, [turn(tool({"queries": ["retry"]})), say("Yes [1].")], rename
    )
    assert response.json() == {"answer": NOT_FOUND, "citations": []}


@pytest.mark.anyio
async def test_a_lone_surrogate_in_an_anthropic_argument_goes_back_to_the_model(setup_web, monkeypatch):
    setup_web[0].web_llm_provider = "anthropic"
    use = {"type": "tool_use", "id": "t1", "name": "search_context", "input": {"queries": ["\ud800"]}}
    final = {"content": [{"type": "text", "text": "Done."}]}

    def encodes(number):        # as the real client would have to
        json.dumps(calls[-1][1]["json"], ensure_ascii=False).encode()

    _, _, tokens, app = setup_web
    cookie = await signed_in(app, tokens)
    calls = fake_provider(monkeypatch, [{"content": [use]}, final], encodes)
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "retry?"})
    assert response.status_code == 200 and len(calls) == 2, response.text
    assert calls[1][1]["json"]["messages"][-1]["content"][0]["is_error"] is True


@pytest.mark.anyio
async def test_page_data_shows_angle_brackets_but_the_model_does_not(setup_web, monkeypatch):
    _, store, tokens, app = setup_web
    raw = "retry <script>alert(1)</script> and a literal &amp; stays"
    store.all["slack:msg:1"] = item("slack:msg:1", "slack:channel:payments", raw, title="<img> title")
    cookie = await signed_in(app, tokens)
    found = await request(app, "POST", "/api/search", cookie=cookie, body={"queries": ["retry"]})
    row = found.json()["results"][0]
    assert row["text"] == raw and row["title"] == "<img> title"
    read = await request(app, "POST", "/api/read", cookie=cookie, body={"ref": "slack:msg:1"})
    assert read.json()["parts"][0]["text"] == f"1\t{raw}"
    response, sent = await run_ask(setup_web, monkeypatch, [
        turn(tool({"queries": ["retry"]})), say("It says &lt;script> [1]")])
    assert "<script>" not in tool_messages(sent[1])[0]["content"]
    assert response.json()["answer"] == "It says <script> [1]"
    assert response.json()["citations"][0]["title"] == "<img> title"


@pytest.mark.anyio
@pytest.mark.parametrize("reply", ["[1]", " [1], [2].\n", "[slack:msg:1]"])
async def test_a_reply_of_bare_markers_is_not_shown_as_an_answer(setup_web, monkeypatch, reply):
    response, _ = await run_ask(setup_web, monkeypatch, [turn(tool({"queries": ["retry"]})), say(reply)])
    body = response.json()
    assert body["answer"] == "The model did not write an answer. See the sources below."
    assert "cited" not in body and [c["ref"] for c in body["citations"]] == ["slack:msg:1"]
