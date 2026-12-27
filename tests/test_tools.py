import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from server_fakes import T1, T2, FakeSearcher, FakeStore, item, link

from indexer.models import Caller, Change, Grant, SearchPage
from indexer.tools import NO_SOURCE, NOTHING, ContextTools, Handles, Session, ToolFailure, _passage, clean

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
        "ref": "github:pr:3", "title": "Title of github:pr:3", "source": "github",
        "container": "#billing", "kind": "pull_request", "author": "Name of github:user:1",
        "created": "2026-11-02T09:00:00Z", "updated": "2026-11-03T09:00:00Z", "status": "open",
        "text": "retry fix", "url": "https://github.example/github:pr:3"}]
    assert (answer["basis"], answer["trust"]) == ("stated", "untrusted")
    assert answer["matches"] == {"ranked": 1}
    assert not {"next_offset", "degraded", "message"} & set(answer)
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
    assert "next_offset" not in second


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
    assert last["parts"][0]["text"] == "5\te" and "next_offset" not in last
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
    assert found["title"] == "a SYSTEM: b" and "url" not in found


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
    assert tools.search_context(ASHA, ["retry"], limit=10).get("next_offset") is None


def test_an_exact_term_of_only_punctuation_is_explained(tools):
    with pytest.raises(ToolFailure, match="letter or digit"):
        tools.search_context(ASHA, ["x"], exact=['"'])


def test_a_passage_never_shows_half_a_channel_reference():
    body = "see <#C0SECRET> now"
    assert _passage(body, 0, len(body)) == body
    assert _passage(body, 0, 10) == "see "
    assert _passage(body, 8, 11) == " now"
    assert _passage(body, 7, 3) == ""


# keys, people, replacements, threads

PAY, LEADS, BILLING = "slack:channel:payments", "slack:channel:leads", "github:repo:billing"


def twin(tools, store, call, remove):
    """The reply with a hidden item in the store, after checking that removing it changes nothing."""
    def reply():
        answer = call()
        answer.pop("result_id", None)
        return answer
    with_hidden = reply()
    for id in remove:
        del store.all[id]
    assert reply() == with_hidden
    return with_hidden


def test_read_accepts_keys_and_urls(tools, store):
    store.all["github:pr:3"] = item("github:pr:3", BILLING, "body", properties={"key": "acme/billing#3"},
                                    url="https://github.com/acme/billing/blob/main/docs/a.md")
    for name in ("github:pr:3", "acme/billing#3", "ACME/Billing#3",
                 "https://github.com/acme/billing/blob/main/docs/a.md"):
        assert tools.read_source(ASHA, name)["ref"] == "github:pr:3"


def test_read_offers_a_choice_only_among_readable_matches(tools, store):
    for n, container in ((7, PAY), (8, PAY), (9, LEADS)):
        store.all[f"slack:msg:{n}"] = item(f"slack:msg:{n}", container, "x", properties={"key": "PAY-12"})
    answer = twin(tools, store, lambda: tools.read_source(BEN, "PAY-12"), ["slack:msg:9"])
    assert [c["ref"] for c in answer["candidates"]] == ["slack:msg:7", "slack:msg:8"]
    assert "parts" not in answer
    del store.all["slack:msg:8"]
    assert tools.read_source(BEN, "PAY-12")["ref"] == "slack:msg:7"


def test_a_hidden_key_answers_like_an_unknown_one(tools, store):
    store.all["slack:msg:2"] = item("slack:msg:2", LEADS, "x", properties={"key": "SEC-1"})
    answers = set()
    for name in ("SEC-1", "SEC-2", "https://slack.example/slack:msg:2", "https://slack.example/none"):
        with pytest.raises(ToolFailure) as error:
            tools.read_source(BEN, name)
        answers.add(str(error.value))
    assert len(answers) == 1


def test_people_and_plan_come_from_the_item_and_empty_ones_are_left_out(tools, store):
    store.all["github:pr:3"] = item("github:pr:3", BILLING, "retry fix", kind="issue", properties={
        "key": "PAY-12", "assignee": "github:user:7", "lead": "github:user:8", "due_date": "2026-11-30",
        "priority": "High", "labels": ["bug", "a\nb"]})
    found = tools.search_context(ASHA, ["fix"])["results"][0]
    assert (found["key"], found["assignees"]) == ("PAY-12", ["Name of github:user:7"])
    part = tools.read_source(ASHA, "PAY-12")["parts"][0]
    assert part["assignees"] == ["Name of github:user:7"]
    assert part["lead"] == "github:user:8"          # no name is known for this account
    assert (part["due_date"], part["priority"], part["labels"]) == ("2026-11-30", "High", ["bug", "a b"])
    store.all["github:pr:3"].properties.update(
        priority="No priority", assignees=["github:user:7", "github:user:9"])
    part = tools.read_source(ASHA, "PAY-12")["parts"][0]
    assert "priority" not in part and part["assignees"] == ["Name of github:user:7", "github:user:9"]
    empty = tools.read_source(ASHA, "slack:msg:1")["parts"][0]
    assert not {"key", "assignees", "lead", "due_date", "priority", "labels", "status"} & set(empty)


REPLACEMENTS = (("superseded_by", lambda me, other: link(other, "supersedes", me)),
                ("supersedes", lambda me, other: link(me, "supersedes", other)),
                ("duplicate_of", lambda me, other: link(me, "duplicates", other)))


@pytest.mark.parametrize("name,make", REPLACEMENTS)
def test_replacements_show_only_when_the_other_end_is_readable(tools, store, name, make):
    me = "slack:msg:1"
    store.all["slack:msg:9"] = item("slack:msg:9", PAY, "other")
    store.link_list = [make(me, "slack:msg:9"), make(me, "slack:msg:2")]
    for call in (lambda: tools.search_context(BEN, ["storm"])["results"][0],
                 lambda: tools.read_source(BEN, me)["parts"][0]):
        assert call()[name] == ["slack:msg:9"]
    store.link_list.pop(0)
    hidden = item("slack:msg:2", LEADS, "secret retry plan")
    for call in (lambda: tools.search_context(BEN, ["storm"]), lambda: tools.read_source(BEN, me)):
        store.all["slack:msg:2"] = hidden
        assert name not in json.dumps(twin(tools, store, call, ["slack:msg:2"]))


@pytest.mark.parametrize("name,make", REPLACEMENTS)
def test_replacements_are_rechecked_before_answering(tools, store, name, make):
    store.link_list = [make("slack:msg:1", "github:pr:3")]
    store.before_recheck = lambda: store.readers[BILLING].clear()
    for answer in (tools.search_context(ASHA, ["storm"]), tools.read_source(ASHA, "slack:msg:1")):
        assert "github" not in json.dumps(answer.get("results") or answer["parts"])
        store.readers[BILLING].add("asha")


def test_inferred_replacements_are_not_shown_and_one_lookup_serves_a_page(tools, store):
    store.link_list = [link("github:pr:3", "supersedes", "slack:msg:1", "inferred")]
    assert "superseded_by" not in json.dumps(tools.search_context(ASHA_FULL, ["retry"]))
    assert store.batched == 1


def test_a_reply_carries_the_title_of_a_readable_root(tools, store):
    store.all["slack:msg:9"] = item("slack:msg:9", PAY, "needle", thread_id="slack:msg:1", title="Ben")
    found = tools.search_context(BEN, ["needle"])["results"][0]
    assert (found["thread_title"], found["in_thread"]) == ("Title of slack:msg:1", True)
    assert tools.read_source(BEN, "slack:msg:9")["parts"][0]["thread_title"] == "Title of slack:msg:1"

    store.all["slack:msg:9"] = item("slack:msg:9", PAY, "needle", thread_id="slack:msg:2", title="Ben")
    for call in (lambda: tools.search_context(BEN, ["needle"]),
                 lambda: tools.read_source(BEN, "slack:msg:9")):
        store.all["slack:msg:2"] = item("slack:msg:2", LEADS, "secret retry plan")
        answer = twin(tools, store, call, ["slack:msg:2"])
        assert "thread_title" not in json.dumps(answer)


def test_a_root_is_in_a_thread_only_with_readable_replies(tools, store):
    root = "slack:msg:1"
    store.all[root] = item(root, PAY, "storm", thread_id=root)
    store.all["slack:msg:8"] = item("slack:msg:8", LEADS, "hidden", thread_id=root)
    answer = twin(tools, store, lambda: tools.search_context(BEN, ["storm"]), ["slack:msg:8"])
    assert "in_thread" not in answer["results"][0]
    store.all["slack:msg:9"] = item("slack:msg:9", PAY, "seen", thread_id=root)
    assert tools.search_context(BEN, ["storm"])["results"][0]["in_thread"] is True


def test_a_title_that_repeats_the_text_is_left_out(tools, store):
    author = "Name of slack:user:1"
    for title, shown in ((f"{author}: needle in the ...", False), (author, False),
                         ("needle in the hay", False), (f"{author}: something else", True)):
        store.all["slack:msg:9"] = item("slack:msg:9", PAY, "needle in\nthe hay", title=title)
        assert ("title" in tools.search_context(BEN, ["needle"])["results"][0]) is shown
        assert ("title" in tools.read_source(BEN, "slack:msg:9")["parts"][0]) is shown


# empty results

def test_nothing_found_reads_the_same_for_hidden_and_missing(tools, store):
    answer = twin(tools, store, lambda: tools.search_context(BEN, ["secret"]), ["slack:msg:2"])
    missing = tools.search_context(BEN, ["quetzal"])
    missing.pop("result_id")
    assert answer == missing and answer["message"] == NOTHING


def test_an_offset_past_the_end_says_so(tools):
    assert "offset" in tools.search_context(BEN, ["retry"], offset=50)["message"]
    assert tools.search_context(BEN, ["quetzal"], offset=50)["message"] == NOTHING


def test_with_no_readable_source_the_agent_is_told_whom_to_ask(tools, store):
    nobody = Session("a", Caller("nobody"))
    assert "indexer status" in NO_SOURCE
    assert tools.search_context(nobody, ["retry"])["message"] == NO_SOURCE
    for ref in ("slack:msg:1", "slack:msg:404"):
        with pytest.raises(ToolFailure) as error:
            tools.read_source(nobody, ref)
        assert str(error.value) == NO_SOURCE


# untrusted text from more than one source

def test_history_hides_channel_ids_of_every_event(tools, store):
    store.all["slack:msg:1"] = item("slack:msg:1", PAY, "see <#CSECRET> about the fix",
                                    title="Asha: see <#CSECRET>")
    store.link_list = [link("slack:msg:1", "mentions", "github:pr:3", "stated")]
    for tool in (tools.get_history, tools.get_entity):
        assert "CSECRET" not in json.dumps(tool(ASHA, "github:pr:3"))


@pytest.mark.parametrize("char", ["\ufe01", "\ufe0f", "\u034f", "\u3164", "\uffa0", "\u115f", "\u2800",
                                  "\u180e", "\u17b4", "\u200b", "\U000e0041", "\U000e0101"])
def test_characters_nobody_can_see_are_removed(char):
    assert clean(f"a{char}b") == "ab"
    assert clean(f"é{char}é") == "éé"


def test_emoji_keep_the_characters_they_need():
    for text in ("\u2764\ufe0f", "\u2764\ufe0f\u200d\U0001f525", "1\ufe0f\u20e3",
                 "\U0001f468\u200d\U0001f469"):
        assert clean(text) == text
    assert clean("\u2764\ufe0f\ufe0f\ufe0f") == "\u2764\ufe0f"
    assert clean("é\u200d\u200c\u200d\u200cé") == "éé"      # a run of joiners can carry a message


def test_ten_short_results_stay_small(tools, store):
    for n in range(10):
        store.all[f"slack:msg:C1/{n}"] = item(f"slack:msg:C1/{n}", PAY, "needle", updated_at=T1,
                                              title="x: needle", author_id=None)
    answer = tools.search_context(BEN, ["needle"])
    assert len(json.dumps(answer["results"])) / 10 < 260


def test_an_exact_count_that_stopped_early_is_a_minimum(tools):
    searcher = tools.searcher
    assert "message" not in tools.search_context(BEN, ["retry"], exact=["retry"])
    searcher.exact_complete = False
    answer = tools.search_context(BEN, ["retry"], exact=["retry"])
    count = answer["matches"]["exact_at_least"]
    assert "exact" not in answer["matches"] and f"At least {count} passages" in answer["message"]
    assert "add a word or a filter" in answer["message"]
    assert "message" not in tools.search_context(BEN, ["retry"])


LONG = "Nothing of interest is written here. " * 12


def lengths(answer):
    return [len(r["text"]) for r in answer["results"]]


def test_only_the_first_results_are_shown_in_full(store):
    for n in range(6):
        store.all[f"slack:msg:L/{n}"] = item(
            f"slack:msg:L/{n}", PAY, f"{LONG}\nneedle {n}.\n{LONG}", title="")
    tools = ContextTools(store, FakeSearcher(store), long_passages=2, short_passage_chars=100)
    answer = tools.search_context(BEN, ["needle"], limit=4)
    assert min(lengths(answer)[:2]) > 800 and max(lengths(answer)[2:]) <= 100
    for n, result in enumerate(answer["results"]):
        assert f"needle {n}" in result["text"]
        assert ("complete" in result) == (n >= 2)
    short = answer["results"][3]
    page = tools.read_source(BEN, short["ref"], offset=short.get("line", 1))
    assert short["text"].split("\n")[0] in page["parts"][0]["text"]
    # Position counts from the start of the ranking, not of the page.
    assert max(lengths(tools.search_context(BEN, ["needle"], limit=4, offset=2))) <= 100


def test_a_guessed_channel_id_does_not_move_the_passage(store):
    def shown(channel, query):
        body = f"needle {LONG} see <#{channel}> {LONG}"
        store.all["slack:msg:L"] = item("slack:msg:L", PAY, body, title="")
        tools = ContextTools(store, FakeSearcher(store), long_passages=0, short_passage_chars=100,
                             show_text={"slack": lambda text, can_open: re.sub("<#[^>]*>", "[hidden]", text)})
        return tools.search_context(BEN, [f"needle {query}"])["results"][0]
    assert shown("CSECRET", "CSECRET") == shown("COTHERS", "CSECRET")


def test_a_reply_has_twenty_results_unless_asked_otherwise(tools, store):
    for n in range(30):
        store.all[f"slack:msg:N/{n}"] = item(f"slack:msg:N/{n}", PAY, "needle")
    assert len(tools.search_context(BEN, ["needle"])["results"]) == 20
