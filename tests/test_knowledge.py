import json
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from indexer.claims import extract_claims
from indexer.knowledge import current_state, exact_items, extract_refs, find_entity, history
from indexer.models import Caller, Change, Item, Link, Ref, Scope
from indexer.ontology import Glossary, Term

NOW = datetime(2026, 12, 1, tzinfo=UTC)
DAY = timedelta(days=1)
PERMALINK = "https://acme.slack.com/archives/C1/p1712345678901234"


def item(id: str, body: str = "", *, container="pub", kind="issue", title="", day=0, **more) -> Item:
    source = id.split(":")[0]
    return Item(id, source, container, kind, title, body, NOW + day * DAY, NOW + day * DAY, **more)


def ticket(key: str, body: str = "", **more) -> Item:
    properties = {"key": key, **more.pop("properties", {})}
    return item(f"linear:{key}", body, properties=properties, **more)


class FakeStore:
    """Resolves references as the contract describes. `leaky` returns links without checking their ends."""

    def __init__(self, *items: Item, links=(), changes=(), people=None, leaky=False) -> None:
        self.all = {i.id: i for i in items}
        self._links, self._changes, self.people, self.leaky = list(links), list(changes), people or {}, leaky

    def items(self, scope: Scope, ids: Sequence[str]) -> dict[str, Item]:
        return {i: self.all[i] for i in ids if i in self.all and self.all[i].container_id in scope.containers}

    def find(self, scope: Scope, keys: Sequence[str]) -> dict[str, list[str]]:
        found = {}
        for key in keys:
            ids = [i.id for i in self.items(scope, list(self.all)).values()
                   if key.casefold() in {str(i.properties.get("key")).casefold(), str(i.url).casefold()}]
            if ids:
                found[key] = ids
        return found

    def links(self, scope: Scope, item_id: str) -> list[Link]:
        links = list(self._links)
        for source in self.all.values():
            for ref in extract_refs(source):
                for target in self.find(Scope(scope.caller, frozenset({"pub", "secret"}), 1), [ref.key]
                                        ).get(ref.key, []):
                    links.append(Link(source.id, ref.rel, target, "stated", (source.id,), "text"))
        def ok(link: Link) -> bool:
            ends = [e for e in (link.src, link.dst, *link.evidence) if ":user:" not in e]
            return self.leaky or len(self.items(scope, ends)) == len(set(ends))
        return [k for k in links if item_id in (k.src, k.dst) and ok(k)]

    def thread(self, scope: Scope, thread_id: str) -> list[Item]:
        return [i for i in self.items(scope, list(self.all)).values() if thread_id in (i.id, i.thread_id)]

    def changes(self, scope: Scope, item_id: str) -> list[Change]:
        return [c for c in self._changes if c.item_id in self.items(scope, [item_id])]

    def person_of(self, principal_id: str) -> str | None:
        return self.people.get(principal_id)


def scope(*containers: str) -> Scope:
    return Scope(Caller("p"), frozenset(containers), 1)


PUB, BOTH = scope("pub"), scope("pub", "secret")


# References in text

@pytest.mark.parametrize(("text", "keys"), [
    ("See ENG-1423, and eng-5 or XENG-1x", ["ENG-1423"]),
    ("https://github.com/acme/billing/pull/12#issuecomment-9.", ["acme/billing#12"]),
    ("acme/billing#7 and https://github.com/acme/billing/issues/8", ["acme/billing#8", "acme/billing#7"]),
    ("https://linear.app/acme/issue/ENG-9/fix-ENG-10", ["ENG-9"]),
    (f"<{PERMALINK}|this thread>", [PERMALINK]),
    (f"<{PERMALINK}?thread_ts=1.2&amp;cid=C1>", [PERMALINK, f"{PERMALINK}?thread_ts=1.2&cid=C1"]),
    ("https://example.com/ENG-1/pull and #12", []),
    ("nothing here", []),
])
def test_references_found_in_text(text, keys):
    assert extract_refs(item("slack:1", text, kind="message")) == [Ref("mentions", k) for k in keys]


def test_short_github_numbers_use_the_items_own_repository():
    pr = item("github:1", "Follows #7", kind="pull_request", properties={"key": "acme/billing#12"})
    assert extract_refs(pr) == [Ref("mentions", "acme/billing#7")]


def test_no_reference_to_itself_and_no_repeats():
    assert extract_refs(ticket("ENG-1", "ENG-1 ENG-2 ENG-2", title="ENG-2")) == [Ref("mentions", "ENG-2")]


@pytest.mark.parametrize(("text", "rel"), [
    ("Supersedes ENG-1.", "supersedes"), ("This issue replaces ENG-1", "supersedes"),
    ("ENG-1 is related", "mentions"), ("This does not supersede ENG-1", "mentions"),
    ("This supersedes ENG-1?", "mentions"), ("Maybe this supersedes ENG-1", "mentions"),
    ("ENG-5 supersedes ENG-1", "mentions"), ("> Supersedes ENG-1", "mentions"),
])
def test_only_a_plain_statement_supersedes(text, rel):
    assert Ref(rel, "ENG-1") in extract_refs(ticket("ENG-2", text))


def test_urls_the_source_attached_are_recorded_and_win_over_text():
    pull, page = "https://github.com/acme/billing/pull/12", "https://docs.example.com/plan"
    source = ticket("ENG-1", "acme/billing#12, ENG-2", properties={"linked_urls": [pull, page]})
    assert extract_refs(source) == [
        Ref("mentions", pull, "recorded"), Ref("mentions", "acme/billing#12", "recorded"),
        Ref("mentions", page, "recorded"), Ref("mentions", "ENG-2")]
    assert extract_refs(ticket("ENG-1", properties={"linked_urls": None})) == []


@pytest.mark.parametrize("unit", [" ", "a", "A", "a/", "-", "this ", "#1 ", "http://", "A-1 ", "&", "is "])
def test_hostile_text_does_not_stall_the_sync(unit):
    start = time.process_time()
    extract_refs(ticket("ENG-1", unit * 50_000))
    assert time.process_time() - start < 2


# Exact resolution

def test_exact_ids_resolve_within_scope_only():
    store = FakeStore(ticket("ENG-1"), ticket("ENG-2", container="secret"))
    assert exact_items(store, PUB, "status of eng-1 and ENG-2 and ENG-3?") == ["linear:ENG-1"]
    assert exact_items(store, PUB, "linear:ENG-1") == ["linear:ENG-1"]
    assert exact_items(store, PUB, "linear:ENG-2") == exact_items(store, PUB, "linear:ENG-404") == []


def test_find_entity_uses_ids_then_approved_names_within_scope():
    store = FakeStore(ticket("ENG-1"), ticket("ENG-2", container="secret"))
    glossary = Glossary([Term("Stripe cutover", "Moving billing.", frozenset({"pub"}), ("billing migration",),
                              ("linear:ENG-1", "linear:ENG-2"), "dana", NOW)])
    assert [i.id for i in find_entity(store, PUB, "eng-1")] == ["linear:ENG-1"]
    assert find_entity(store, PUB, "billing migration") == []
    assert [i.id for i in find_entity(store, PUB, "Billing migration", glossary)] == ["linear:ENG-1"]
    assert find_entity(store, scope("other"), "billing migration", glossary) == []
    assert find_entity(store, PUB, "ENG-2", glossary) == []


# Current state

def owned(**properties) -> Item:
    return ticket("ENG-1", status="open", properties=properties)


def test_ownership_facts_stay_separate():
    store = FakeStore(
        owned(assignee="linear:user:a", lead="linear:user:b", code_owners=["github:user:c"]),
        changes=[Change("linear:ENG-1", "assignee", None, "linear:user:a", NOW + DAY)])
    view = current_state(store, PUB, "linear:ENG-1")
    assert [f.value for f in view.assignees] == ["linear:user:a"]
    assert [f.value for f in view.leads] == ["linear:user:b"]
    assert [f.value for f in view.code_owners] == ["github:user:c"]
    assert view.claimed_owners == () and view.conflicts == ()   # different roles are not a conflict
    assert view.assignees[0].since == NOW + DAY and view.assignees[0].evidence == ("linear:ENG-1",)
    assert view.fields["status"].value == "open" and view.type == "WorkItem"


def test_hidden_and_missing_items_look_the_same():
    store = FakeStore(ticket("ENG-1", container="secret"))
    for view in (current_state, history):
        assert view(store, PUB, "linear:ENG-1") is None
        assert view(store, PUB, "linear:ENG-404") is None


@pytest.mark.parametrize("leaky", [False, True])
def test_a_link_with_one_hidden_end_or_hidden_evidence_leaves_no_trace(leaky):
    base = (ticket("ENG-1"), ticket("ENG-2"))
    hidden = ticket("ENG-3", "ENG-1. Supersedes ENG-1.", container="secret")
    links = [Link("linear:ENG-3", "blocks", "linear:ENG-1", "recorded", ("linear:ENG-1",)),
             Link("linear:ENG-1", "blocks", "linear:ENG-2", "recorded", ("linear:ENG-3",)),
             Link("linear:ENG-1", "assigned_to", "linear:user:z", "recorded", ("linear:ENG-3",)),
             Link("linear:ENG-1", "blocks", "linear:ENG-2", "recorded", ())]
    with_hidden = FakeStore(*base, hidden, links=links, leaky=leaky)
    without = FakeStore(*base)
    for view in (current_state, history):
        assert view(with_hidden, PUB, "linear:ENG-1") == view(without, PUB, "linear:ENG-1")
    # With full access all but the link without evidence show.
    assert len(current_state(with_hidden, BOTH, "linear:ENG-1").links) == 3


def test_a_field_naming_a_hidden_item_is_left_out():
    changed = Change("linear:ENG-1", "project", "linear:SEC", None, NOW)
    store = FakeStore(owned(project="linear:SEC"), item("linear:SEC", container="secret"), changes=[changed])
    assert "project" not in current_state(store, PUB, "linear:ENG-1").fields
    events = history(store, PUB, "linear:ENG-1").events
    assert all("linear:SEC" not in (e.old, e.new) for e in events)
    assert current_state(store, BOTH, "linear:ENG-1").fields["project"].value == "linear:SEC"


def test_field_and_history_disagreeing_is_a_conflict():
    store = FakeStore(owned(assignee="linear:user:a"),
                      changes=[Change("linear:ENG-1", "assignee", "linear:user:a", "linear:user:b", NOW)])
    [conflict] = current_state(store, PUB, "linear:ENG-1").conflicts
    assert conflict.about == "assignee"
    assert [f.value for f in conflict.facts] == ["linear:user:a", "linear:user:b"]


# Claimed ownership

class ClaimLLM:
    name = "fake"

    def __init__(self, reply: str) -> None:
        self.reply = reply

    def complete(self, system: str, user: str) -> str:
        return self.reply


def claimed(message: Item, person: str, *others: Item):
    reply = json.dumps({"claims": [{"kind": "ownership", "statement": "Takes it.", "item": message.id,
                                    "quote": message.body, "subject": "ENG-1", "person": person}]})
    [claim] = extract_claims([message, *others], ClaimLLM(reply)).claims
    return claim


SAM = item("slack:1", "I will take ENG-1", kind="message", day=2, author_id="slack:user:sam")


def test_ownership_conflict_is_returned_not_resolved():
    store = FakeStore(owned(assignee="linear:user:a"), SAM,
                      people={"linear:user:a": "asha", "slack:user:sam": "sam"})
    view = current_state(store, PUB, "linear:ENG-1", claims=[claimed(SAM, "slack:user:sam")])
    assert [f.value for f in view.assignees] == ["linear:user:a"]
    [claim_fact] = view.claimed_owners
    assert (claim_fact.basis, claim_fact.evidence) == ("claimed", ("slack:1",))
    assert claim_fact.since == NOW + 2 * DAY
    [conflict] = view.conflicts
    assert conflict.about == "owner"
    assert [f.value for f in conflict.facts] == ["linear:user:a", "slack:user:sam"]
    assert view.evidence_ids == ("linear:ENG-1", "slack:1")


def test_the_same_person_in_two_tools_is_not_a_conflict():
    store = FakeStore(owned(assignee="linear:user:sam"), SAM,
                      people={"linear:user:sam": "sam", "slack:user:sam": "sam"})
    view = current_state(store, PUB, "linear:ENG-1", claims=[claimed(SAM, "slack:user:sam")])
    assert len(view.claimed_owners) == 1 and view.conflicts == ()


def test_a_claim_with_one_hidden_input_changes_nothing():
    secret = item("slack:2", "psst", kind="message", container="secret")
    store = FakeStore(owned(assignee="linear:user:a"), SAM, secret)
    claim = claimed(SAM, "slack:user:sam", secret)
    plain = current_state(store, PUB, "linear:ENG-1")
    assert current_state(store, PUB, "linear:ENG-1", claims=[claim]) == plain
    assert current_state(store, BOTH, "linear:ENG-1", claims=[claim]).conflicts


# Supersession

def test_superseded_by_is_found_from_every_plain_statement():
    old, new = ticket("ENG-1"), ticket("ENG-9")
    said = item("slack:1", "FYI ENG-1 is superseded by ENG-9.", kind="message")
    for store, evidence in [
        (FakeStore(old, new, links=[Link(new.id, "supersedes", old.id, "recorded", (new.id,))]), new.id),
        (FakeStore(old, replace(new, body="Supersedes ENG-1")), new.id),
        (FakeStore(replace(old, body="Superseded by ENG-9"), new), old.id),
        (FakeStore(old, new, said), said.id),
    ]:
        [fact] = current_state(store, PUB, old.id).superseded_by
        assert (fact.value, fact.evidence) == (new.id, (evidence,))
        assert history(store, PUB, old.id).superseded_by == (fact,)
        assert current_state(store, PUB, new.id).superseded_by == ()


@pytest.mark.parametrize("text", [
    "ENG-1 might be superseded by ENG-9", "Is ENG-1 superseded by ENG-9?", "ENG-1 is not superseded by ENG-9",
    "If ENG-1 is superseded by ENG-9 we win", "Superseded by ENG-9, unlike ENG-1", "ENG-1, ENG-9",
])
def test_unclear_text_never_supersedes(text):
    store = FakeStore(ticket("ENG-1"), ticket("ENG-9"), item("slack:1", text, kind="message"))
    assert current_state(store, PUB, "linear:ENG-1").superseded_by == ()


def test_inferred_links_never_supersede():
    guess = Link("linear:ENG-9", "supersedes", "linear:ENG-1", "inferred", ("linear:ENG-9",))
    store = FakeStore(ticket("ENG-1"), ticket("ENG-9"), links=[guess])
    assert current_state(store, PUB, "linear:ENG-1").superseded_by == ()


def test_hidden_replacement_is_not_revealed():
    said = item("slack:1", "ENG-1 is superseded by ENG-9", kind="message")
    store = FakeStore(ticket("ENG-1"), ticket("ENG-9", container="secret"), said)
    assert current_state(store, PUB, "linear:ENG-1").superseded_by == ()


def test_two_replacements_and_mutual_replacement_are_conflicts():
    two = FakeStore(ticket("ENG-1"), ticket("ENG-8", "Supersedes ENG-1"), ticket("ENG-9", "Supersedes ENG-1"))
    assert [c.about for c in current_state(two, PUB, "linear:ENG-1").conflicts] == ["superseded_by"]
    loop = FakeStore(ticket("ENG-1", "Supersedes ENG-2"), ticket("ENG-2", "Supersedes ENG-1"))
    assert [c.about for c in current_state(loop, PUB, "linear:ENG-1").conflicts] == ["superseded_by"]


# History

def test_history_orders_changes_and_linked_discussion():
    root = item("slack:1", "Slipping, see ENG-1", kind="message", day=1)
    reply = item("slack:2", "Finance asked for it", kind="message", day=3, thread_id="slack:1")
    comment = item("linear:c1", "Agreed", kind="comment", day=4, thread_id="linear:ENG-1")
    store = FakeStore(ticket("ENG-1"), root, reply, comment, item("slack:9", "unrelated", kind="message"),
                      changes=[Change("linear:ENG-1", "due_date", "30 Sep", "15 Nov", NOW + 2 * DAY, "u")])
    view = history(store, PUB, "linear:ENG-1")
    assert [(e.kind, e.item_id) for e in view.events] == [
        ("created", "linear:ENG-1"), ("discussion", "slack:1"), ("change", "linear:ENG-1"),
        ("discussion", "slack:2"), ("discussion", "linear:c1")]
    assert (view.events[2].field, view.events[2].old, view.events[2].new) == ("due_date", "30 Sep", "15 Nov")
    assert view.events[3].text == "Finance asked for it"
    assert set(view.evidence_ids) == {"linear:ENG-1", "slack:1", "slack:2", "linear:c1"}


def test_history_hides_discussion_in_unreadable_channels():
    secret = item("slack:1", "ENG-1 is doomed", kind="message", container="secret")
    store = FakeStore(ticket("ENG-1"), secret)
    without = FakeStore(ticket("ENG-1"))
    assert history(store, PUB, "linear:ENG-1") == history(without, PUB, "linear:ENG-1")


def test_long_history_keeps_the_newest_and_says_so():
    changes = [Change("linear:ENG-1", "status", str(n), str(n + 1), NOW + n * DAY) for n in range(9)]
    view = history(FakeStore(ticket("ENG-1"), changes=changes), PUB, "linear:ENG-1", limit=3)
    assert [e.new for e in view.events] == ["7", "8", "9"] and view.truncated


def test_a_slack_reply_that_quotes_its_own_link_does_not_refer_to_itself():
    bare = "https://acme.slack.com/archives/C1/p1700000000000002"
    at = datetime(2026, 12, 1, tzinfo=UTC)
    reply = Item("slack:msg:C1/1700000000.000002", "slack", "slack:channel:C1", "message", "Ben",
                 f"As said in {bare}", at, at, url=f"{bare}?thread_ts=1700000000.000001&cid=C1")
    assert extract_refs(reply) == []
