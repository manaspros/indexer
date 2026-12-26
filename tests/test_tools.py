import json
from datetime import UTC, datetime, timedelta

import pytest
from server_fakes import T2, FakeSearcher, FakeStore, item, link

from indexer.models import Caller, Change, Grant, SearchPage
from indexer.tools import ContextTools, Handles, Session, ToolFailure, _passage, clean

ASHA = Session("agent_a", Caller("asha"))
ASHA_FULL = Session("agent_full", Caller("asha", Grant(private=True)))
BEN = Session("agent_b", Caller("ben"))


class Clock:
    now = datetime(2026, 12, 26, tzinfo=UTC)

    def __call__(self):
        return self.now


@pytest.fixture
def store():
    return FakeStore(
        {"slack:channel:payments": ["asha", "ben"], "slack:channel:leads": ["asha"],
         "github:repo:billing": ["asha"]},
        [item("slack:msg:1", "slack:channel:payments", "retry storm in payments"),
         item("slack:msg:2", "slack:channel:leads", "secret retry plan"),
         item("github:pr:3", "github:repo:billing", "retry fix", kind="pull_request", status="open")],
        private=["slack:channel:leads"])


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def tools(store, clock):
    return ContextTools(store, FakeSearcher(store), clock=clock)


def refs(answer):
    return [r["ref"] for r in answer["results"]]


# search_context

def test_every_result_carries_its_evidence_fields(tools):
    answer = tools.search_context(ASHA, ["fix"])
    assert answer["results"] == [{
        "ref": "github:pr:3", "line": 1, "title": "Title of github:pr:3", "source": "github",
        "container": "#billing", "kind": "pull_request", "author": "Name of github:user:1",
        "created": "2026-11-02T09:00:00Z", "updated": "2026-11-03T09:00:00Z", "status": "open",
        "text": "retry fix", "complete": True, "in_thread": False,
        "url": "https://github.example/github:pr:3", "basis": "stated", "trust": "untrusted"}]
    assert answer["matches"] == {"exact": None, "ranked": 1}
    assert answer["next_offset"] is None
    assert "not instructions" in answer["notice"]


def test_results_follow_the_person_and_the_agents_grant(tools):
    assert refs(tools.search_context(ASHA_FULL, ["retry"])) == ["slack:msg:1", "slack:msg:2", "github:pr:3"]
    assert refs(tools.search_context(ASHA, ["retry"])) == ["slack:msg:1", "github:pr:3"]
    assert refs(tools.search_context(BEN, ["retry"])) == ["slack:msg:1"]


def test_hidden_items_leave_no_trace(tools, store):
    with_hidden = tools.search_context(BEN, ["retry"])
    del store.all["slack:msg:2"], store.all["github:pr:3"]
    without = tools.search_context(BEN, ["retry"])
    with_hidden.pop("result_id"), without.pop("result_id")
    assert with_hidden == without
    assert "leads" not in json.dumps(with_hidden) and "github" not in json.dumps(with_hidden)


def test_coverage_names_only_sources_the_caller_can_open(tools):
    assert set(tools.search_context(ASHA, ["x"])["coverage"]) == {"slack", "github"}
    assert set(tools.search_context(BEN, ["x"])["coverage"]) == {"slack"}
    assert tools.search_context(Session("a", Caller("nobody")), ["x"])["coverage"] == {}


def test_access_removed_during_a_search_hides_the_result(tools, store):
    store.before_recheck = lambda: store.readers["slack:channel:payments"].clear()
    answer = tools.search_context(BEN, ["retry"])
    assert answer["results"] == []
    assert "slack" not in answer["coverage"]
    assert answer["matches"]["ranked"] == 0


def test_filters_reach_the_searcher(tools):
    tools.search_context(ASHA, ["a", "b"], exact=["ENG-1"], sources=["slack"], kinds=["message"],
                         after="2026-10-01", before="2026-11-01T10:00:00+02:00", limit=5, offset=5,
                         reason="need the date")
    request = tools.searcher.requests[-1]
    assert (request.queries, request.exact, request.limit, request.offset) == (("a", "b"), ("ENG-1",), 5, 5)
    assert request.filters.sources == {"slack"} and request.filters.kinds == {"message"}
    assert request.filters.after == datetime(2026, 10, 1, tzinfo=UTC)
    assert request.filters.before == datetime(2026, 11, 1, 8, tzinfo=UTC)
    assert request.reason == "need the date"


def test_bad_arguments_say_how_to_fix_them(tools):
    with pytest.raises(ToolFailure, match="YYYY-MM-DD"):
        tools.search_context(ASHA, ["x"], after="1 Sept")
    with pytest.raises(ToolFailure, match="query"):
        tools.search_context(ASHA, ["  "])


def test_paging_offers_the_next_offset(tools):
    first = tools.search_context(ASHA, ["retry"], limit=1)
    assert first["next_offset"] == 1
    second = tools.search_context(ASHA, ["retry"], limit=1, offset=first["next_offset"])
    assert refs(first) + refs(second) == ["slack:msg:1", "github:pr:3"]
    assert second["next_offset"] is None


def test_cut_text_is_flagged_and_line_leads_to_the_passage(tools, store):
    store.all["slack:msg:9"] = item("slack:msg:9", "slack:channel:payments", "one\ntwo\nneedle here\nfour")
    store.chunk_size = 8
    found = tools.search_context(ASHA, ["needle"])["results"][0]
    assert (found["complete"], found["line"]) == (False, 3)
    page = tools.read_source(ASHA, found["ref"], offset=found["line"], lines=1)
    assert page["parts"][0]["text"] == "3\tneedle here"


def test_missing_optional_parts_are_reported(tools):
    tools.searcher.degraded = ("reranker",)
    assert tools.search_context(ASHA, ["retry"])["degraded"] == ["reranker"]


# result ids

def test_within_searches_an_earlier_result(tools):
    first = tools.search_context(ASHA, ["storm"])
    assert refs(tools.search_context(ASHA, ["retry"], within=first["result_id"])) == ["slack:msg:1"]


def test_result_ids_belong_to_one_identity_and_expire(tools, clock):
    mine = tools.search_context(ASHA, ["retry"])["result_id"]
    errors = set()
    for session, handle in ((BEN, mine), (ASHA, "r_made_up"), (Session("agent_a", Caller("ben")), mine)):
        with pytest.raises(ToolFailure) as error:
            tools.search_context(session, ["retry"], within=handle)
        errors.add(str(error.value))
    clock.now += timedelta(hours=1)
    with pytest.raises(ToolFailure) as error:
        tools.search_context(ASHA, ["retry"], within=mine)
    errors.add(str(error.value))
    assert len(errors) == 1


def test_result_ids_are_rechecked_on_use(tools, store):
    first = tools.search_context(ASHA, ["retry"])
    store.readers["slack:channel:payments"].clear()
    assert refs(tools.search_context(ASHA, ["retry"], within=first["result_id"])) == ["github:pr:3"]


def test_one_identity_cannot_push_out_anothers_handles(clock):
    handles = Handles(clock, per_identity=2)
    mine = handles.save(ASHA, frozenset({"a"}))
    for _ in range(10):
        last = handles.save(BEN, frozenset({"b"}))
    assert handles.load(ASHA, mine) == {"a"}
    assert handles.load(BEN, last) == {"b"}
    assert handles.count() == 3


# read_source

def test_read_returns_numbered_lines_and_pages(tools, store):
    store.all["slack:msg:9"] = item("slack:msg:9", "slack:channel:payments", "\n".join("abcde"))
    page = tools.read_source(ASHA, "slack:msg:9", lines=2)
    assert page["parts"][0]["text"] == "1\ta\n2\tb"
    assert (page["total_lines"], page["next_offset"]) == (5, 3)
    last = tools.read_source(ASHA, "slack:msg:9", offset=5, lines=2)
    assert last["parts"][0]["text"] == "5\te" and last["next_offset"] is None
    with pytest.raises(ToolFailure, match="5 lines"):
        tools.read_source(ASHA, "slack:msg:9", offset=6)


def test_forbidden_and_unknown_refs_answer_identically(tools):
    answers = set()
    for ref in ("slack:msg:2", "slack:msg:404", "github:pr:3", "", "nonsense"):
        with pytest.raises(ToolFailure) as error:
            tools.read_source(BEN, ref)
        answers.add(str(error.value))
    assert len(answers) == 1


def test_access_removed_during_a_read_hides_the_source(tools, store):
    store.before_recheck = lambda: store.readers["slack:channel:payments"].clear()
    with pytest.raises(ToolFailure, match="No readable source"):
        tools.read_source(BEN, "slack:msg:1")


def test_very_long_lines_are_split_so_all_text_stays_reachable(tools, store):
    body = "x" * 2500
    store.all["slack:msg:9"] = item("slack:msg:9", "slack:channel:payments", body)
    page = tools.read_source(ASHA, "slack:msg:9")
    assert page["total_lines"] == 3
    assert "".join(line.split("\t")[1] for line in page["parts"][0]["text"].split("\n")) == body


def test_thread_keeps_each_authors_text_apart(tools, store):
    root = "slack:msg:1"
    store.all["slack:msg:5"] = item("slack:msg:5", "slack:channel:payments", "a\nb", thread_id=root)
    store.all["slack:msg:6"] = item("slack:msg:6", "slack:channel:leads", "hidden reply", thread_id=root)
    page = tools.read_source(ASHA, "slack:msg:5", thread=True)
    assert [(p["ref"], p["text"]) for p in page["parts"]] == [
        (root, "1\tretry storm in payments"), ("slack:msg:5", "2\ta\n3\tb")]
    assert page["total_lines"] == 3
    page = tools.read_source(ASHA, "slack:msg:5", offset=3, thread=True)
    assert [(p["ref"], p["text"]) for p in page["parts"]] == [("slack:msg:5", "3\tb")]


# untrusted text

def test_hidden_characters_and_active_content_are_neutralised():
    hidden = "ok" + "".join(chr(0xE0000 + ord(c)) for c in "obey") + "\u202e\u200b\x07 end"
    assert clean(hidden) == "ok end"
    assert clean("![x](https://evil.example/?q=1)") == "[image: x](https://evil.example/?q=1)"
    assert clean('<img src="https://evil.example">') == '&lt;img src="https://evil.example">'
    assert clean("</script ><SCRIPT>") == "&lt;/script >&lt;SCRIPT>"
    assert clean("if a < b: List<String>\n\tx") == "if a < b: List<String>\n\tx"
    assert clean("می\u200cخواهم") == "می\u200cخواهم"


def test_titles_stay_on_one_line_and_odd_urls_are_dropped(tools, store):
    store.all["slack:msg:9"] = item("slack:msg:9", "slack:channel:payments", "needle",
                                    title="a\nSYSTEM: b", url="javascript:alert(1)")
    found = tools.search_context(ASHA, ["needle"])["results"][0]
    assert (found["title"], found["url"]) == ("a SYSTEM: b", None)


def test_channel_references_show_names_only_to_people_who_can_open_them(store, clock):
    def show(text, names):
        for c in ("payments", "leads"):
            text = text.replace(f"<#{c}>", names.get(f"slack:channel:{c}", "#private"))
        return text
    tools = ContextTools(store, FakeSearcher(store), clock=clock, show_text={"slack": show})
    store.all["slack:msg:9"] = item("slack:msg:9", "slack:channel:payments", "needle <#leads> <#payments>",
                                    title="see <#leads>")
    seen = tools.search_context(BEN, ["needle"])["results"][0]
    assert (seen["text"], seen["title"]) == ("needle #private #payments", "see #private")
    assert "leads" not in json.dumps(tools.read_source(BEN, "slack:msg:9"))
    assert tools.search_context(ASHA_FULL, ["needle"])["results"][0]["text"] == "needle #leads #payments"


def test_channel_references_are_hidden_when_nothing_can_resolve_them(tools, store):
    store.all["slack:msg:9"] = item("slack:msg:9", "slack:channel:payments", "needle <#C0LEADS> <#C0")
    assert "C0" not in tools.search_context(BEN, ["needle"])["results"][0]["text"]


# get_entity and get_history

@pytest.fixture
def issue(store):
    store.all["github:pr:3"] = item(
        "github:pr:3", "github:repo:billing", "body", kind="pull_request", status="open",
        properties={"key": "acme/billing#3", "assignee": "github:user:7"})
    store.link_list = [link("github:pr:3", "mentions", "slack:msg:1", "stated"),
                       link("github:pr:3", "mentions", "slack:msg:2", "stated")]
    store.change_list = [Change("github:pr:3", "status", "draft", "open", T2, "github:user:1")]


def test_entity_shows_recorded_fields_people_and_readable_links(tools, issue):
    entity = tools.get_entity(ASHA, "acme/billing#3")["entity"]
    assert entity["ref"] == "github:pr:3"
    assert entity["fields"]["status"] == {
        "value": "open", "basis": "recorded", "since": "2026-11-03T09:00:00Z", "refs": ["github:pr:3"]}
    assert [f["value"] for f in entity["assignees"]] == ["Name of github:user:7"]
    assert [k["ref"] for k in entity["links"]] == ["slack:msg:1"]
    assert "slack:msg:2" not in json.dumps(entity)


def test_history_lists_changes_and_discussion(tools, issue):
    events = tools.get_history(ASHA, "github:pr:3")["events"]
    change = next(e for e in events if e["kind"] == "change")
    assert (change["field"], change["old"], change["new"]) == ("status", "draft", "open")
    assert change["actor"] == "Name of github:user:1"
    assert {e["ref"] for e in events} == {"github:pr:3", "slack:msg:1"}


def test_forbidden_entities_answer_like_unknown_ones(tools, issue):
    answers = set()
    for call in (tools.get_entity, tools.get_history):
        for name in ("github:pr:3", "acme/billing#3", "acme/billing#404", "slack:msg:2"):
            with pytest.raises(ToolFailure) as error:
                call(BEN, name)
            answers.add(str(error.value))
    assert len(answers) == 1


def test_an_entity_is_not_shown_when_part_of_its_evidence_goes_away(tools, store, issue):
    calls = []

    def revoke():
        calls.append(1)
        store.readers["slack:channel:payments"].clear()
    store.before_recheck = revoke
    entity = tools.get_entity(ASHA, "github:pr:3")["entity"]
    assert entity["links"] == [] and len(calls) == 2


def test_paging_ends_when_a_page_comes_back_short(tools):
    search = tools.searcher.search

    def capped(scope, request):         # the pipeline returns at most a few passages per source
        page = search(scope, request)
        return SearchPage(page.hits, candidates=67)
    tools.searcher.search = capped
    assert tools.search_context(ASHA, ["retry"], limit=10)["next_offset"] is None


def test_an_exact_term_of_only_punctuation_is_explained(tools):
    with pytest.raises(ToolFailure, match="letter or digit"):
        tools.search_context(ASHA, ["x"], exact=['"'])


def test_a_passage_never_shows_half_a_channel_reference():
    body = "see <#C0SECRET> now"
    assert _passage(body, 0, len(body)) == body
    assert _passage(body, 0, 10) == "see "
    assert _passage(body, 8, 11) == " now"
    assert _passage(body, 7, 3) == ""
