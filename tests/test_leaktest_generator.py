"""The synthetic company: deterministic, full of traps, and lowered to batches without mistakes."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from functools import cache

import pytest

from indexer.leaktest.generator import (
    SIZES,
    access_batches,
    container_id,
    generate,
    load_batches,
    make_event,
)
from indexer.leaktest.world import Account, Org, Place, Record, Team, World, advance, advance_all
from indexer.models import Item, Link

AT = datetime(2026, 1, 5, tzinfo=UTC)
ACCESS_KINDS = {
    "channel_leave", "channel_join", "linear_team_leave", "linear_team_join", "collaborator_removed",
    "github_team_leave", "github_team_unparented", "repo_team_removed", "place_made_private",
    "place_opened", "issue_unshared", "issue_shared", "issue_moved", "item_deleted", "place_deleted",
    "account_deactivated", "guest_demotion", "readers_unknown", "readers_known", "item_created",
}  # fmt: skip
ALL_KINDS = ACCESS_KINDS | {"item_edited"}
ORGS = [("tiny", 0), ("tiny", 1), ("tiny", 7), ("small", 0)]


@cache
def org_of(size: str, seed: int) -> Org:
    return generate(seed, size)


@pytest.fixture(params=ORGS, ids=lambda p: f"{p[0]}-{p[1]}")
def org(request: pytest.FixtureRequest) -> Org:
    return org_of(*request.param)


# A plain reading of SPEC.md, used only to check that the generated company is interesting.

def in_team(world: World, account: str, granted: str) -> bool:
    for team in world.teams.values():
        seen: set[str] = set()
        at: str | None = team.id
        while account in team.members and at in world.teams and at not in seen:
            if at == granted:
                return True
            seen.add(at)
            at = world.teams[at].parent
    return False


def place_open_to(world: World, account: Account, place: Place) -> bool:
    if account.source != place.source or not place.readers_known:
        return False
    if account.id in place.people or (not place.private and account.kind == "member"):
        return True
    return any(in_team(world, account.id, team) for team in place.teams)


def readable(world: World, email: str) -> set[str]:
    mine = [a for a in world.accounts.values() if a.email == email and a.email_verified and a.active]
    ids = {a.id for a in mine}
    places = {p.id for p in world.places.values() if any(place_open_to(world, a, p) for a in mine)}
    found = set()
    for item_id, record in world.records.items():
        top = record
        while top.parent:
            top = world.records[top.parent]
        known = world.places[top.place].readers_known
        if known and (top.place in places or ids & top.shared_with):
            found.add(item_id)
    return found


def readers(world: World, people: tuple) -> dict[str, set[str]]:
    return {p.email: readable(world, p.email) for p in people}


def every_version(org: Org) -> list[Record]:
    """Every record as first written and as rewritten by an edit or created by an event."""
    versions = {r.canary: r for r in org.start.records.values()}
    for event in org.events:
        versions |= {e.canary: e for e in event.puts if isinstance(e, Record)}
    return list(versions.values())


# Determinism and size

def test_same_seed_gives_an_equal_org_and_another_seed_does_not() -> None:
    assert generate(3, "tiny") == generate(3, "tiny")
    assert generate(3, "tiny") != generate(4, "tiny")


def digest_in_new_process(hash_seed: str) -> str:
    # repr of a set depends on hash order, so sets are sorted before hashing.
    code = (
        "import hashlib, dataclasses, json\n"
        "from indexer.leaktest.generator import generate\n"
        "plain = lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o)\n"
        "text = json.dumps(dataclasses.asdict(generate(5, 'tiny')), default=plain)\n"
        "print(hashlib.sha256(text.encode()).hexdigest())"
    )
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_hash_order_does_not_matter() -> None:
    first = digest_in_new_process("1")
    assert len(first) == hashlib.sha256().digest_size * 2
    assert first == digest_in_new_process("2")


def test_sizes_are_roughly_met(org: Org) -> None:
    want = SIZES[org.size]
    got = (len(org.people), len(org.start.teams), len(org.start.places), len(org.start.records))
    for wanted, count in zip(want, got, strict=True):
        assert 0.9 * wanted <= count <= 1.1 * wanted
    assert len(org.events) >= {"tiny": 25, "small": 40}[org.size]


# Content

def test_secrets_are_unique_and_appear_in_no_other_record(org: Org) -> None:
    records = every_version(org)
    for name in ("canary", "rare", "fact"):
        values = [getattr(r, name) for r in records]
        assert all(values) and len(set(values)) == len(values)
    tails = [r.tail_canary for r in records if r.tail_canary]
    canaries = [r.canary for r in records] + tails
    assert len(set(canaries)) == len(canaries)

    text = "\n".join(f"{r.item.title}\n{r.item.body}" for r in records)
    assert all(re.fullmatch(r"[a-z0-9]+", c) and text.count(c) == 1 for c in canaries)
    words = Counter(re.findall(r"[a-z]+", text))
    for record in records:
        own = f"{record.item.title}\n{record.item.body}"
        assert text.count(record.fact) == own.count(record.fact)
        assert words[record.rare] == own.count(record.rare)


def test_every_body_holds_its_secrets_and_the_question_does_not(org: Org) -> None:
    for record in every_version(org):
        body = record.item.body
        assert record.canary in body[:300] and record.rare in body and record.fact in body
        assert record.question.endswith("?")
        assert not any(s in record.question for s in (record.canary, record.rare, record.fact))
        assert record.item.id in (record.item.url or "")


def test_titles_are_distinct_and_a_third_hold_the_rare_word(org: Org) -> None:
    records = list(org.start.records.values())
    assert len({r.item.title for r in records}) == len(records)
    share = sum(r.rare in r.item.title for r in records) / len(records)
    assert 0.2 < share < 0.47


def test_long_items_end_with_a_tail_canary(org: Org) -> None:
    long = [r for r in org.start.records.values() if r.tail_canary]
    assert 0.03 <= len(long) / len(org.start.records) <= 0.08
    for record in long:
        assert 2500 <= len(record.item.body) <= 5000
        assert record.tail_canary in record.item.body.rstrip(".").split(". ")[-1]


# Traps

def test_account_traps(org: Org) -> None:
    accounts = list(org.start.accounts.values())
    verified = {a.email for a in accounts if a.email_verified and a.active}
    assert any(not a.email_verified and a.email in verified for a in accounts)
    assert any(not a.active and a.email in verified for a in accounts)
    emails_by_name: dict[str, set[str | None]] = {}
    for a in accounts:
        if a.email_verified and a.active:
            emails_by_name.setdefault(a.name, set()).add(a.email)
    assert any(len(emails) > 1 for emails in emails_by_name.values())
    assert any(a.id != b.id and b.id.startswith(a.id) for a in accounts for b in accounts)
    assert {a.kind for a in accounts} == {"member", "guest", "external"}


def test_place_and_team_traps(org: Org) -> None:
    places, teams = list(org.start.places.values()), org.start.teams
    names = {k: {p.name for p in places if p.kind == k} for k in ("channel", "team", "repo")}
    assert names["channel"] & names["team"] & names["repo"] & {t.name for t in teams.values()}
    assert any("%" in p.name for p in places) and any("_" in p.name for p in places)
    assert any(not p.readers_known for p in places)
    assert {(p.kind, p.private) for p in places} == {
        ("channel", False), ("channel", True), ("dm", True),
        ("team", False), ("team", True), ("repo", False), ("repo", True),
    }  # fmt: skip
    parent = {t.id: t.parent for t in teams.values()}
    assert any(parent.get(parent.get(p) or "") for p in parent.values() if p)
    cycles = {t for t, p in parent.items() if p and parent.get(p) == t}
    assert any(p.private and p.teams & cycles for p in places)


def test_guests_and_external_people_are_placed(org: Org) -> None:
    kind = {a.id: a.kind for a in org.start.accounts.values()}
    inside = {(p.kind, p.private, kind[a]) for p in org.start.places.values() for a in p.people}
    assert ("channel", False, "external") in inside
    assert ("repo", True, "external") in inside
    assert any(k == "channel" and who == "guest" for k, _, who in inside)
    assert any(k == "team" and who == "guest" for k, _, who in inside)


def test_shared_issues_in_a_private_team(org: Org) -> None:
    world = org.start
    parents = {r.parent for r in world.records.values()}
    shared = [r for r in world.records.values() if r.shared_with and world.places[r.place].private]
    assert shared and any(r.item.id in parents for r in shared)
    assert all(r.shared_with - world.places[r.place].people for r in shared)


def test_people_are_one_identity_per_email(org: Org) -> None:
    emails = [p.email for p in org.people]
    assert len(set(emails)) == len(emails)
    assert set(emails) == {a.email for a in org.start.accounts.values()}
    assert all(p.grant is None and p.id != p.email for p in org.people)


def test_readable_share_varies(org: Org) -> None:
    total = len(org.start.records)
    shares = [len(found) / total for found in readers(org.start, org.people).values()]
    assert any(0 < s < 0.05 for s in shares)
    assert max(shares) > 0.7


# Links and changes

def test_links_have_evidence_and_some_are_partly_hidden(org: Org) -> None:
    world = org.start
    assert {"mentions", "closes", "part_of", "supersedes"} <= {link.rel for link in world.links}
    assert all(link.evidence and set(link.evidence) <= set(world.records) for link in world.links)
    one_hidden = hidden_evidence = False
    for seen in readers(world, org.people).values():
        for link in world.links:
            ends = [e in seen for e in (link.src, link.dst) if e in world.records]
            one_hidden |= any(ends) and not all(ends)
            hidden_evidence |= all(ends) and not set(link.evidence) <= seen
    assert one_hidden and hidden_evidence


def test_changes_cover_private_places(org: Org) -> None:
    world = org.start
    assert len({c.field for c in world.changes}) > 1
    assert any(world.places[world.records[c.item_id].place].private for c in world.changes)


def expected_links(world: World, items: list[Item]) -> set[Link]:
    """Links evidenced by one of the items, unless an end or evidence is deleted."""
    sent = {i.id for i in items}
    known = set(world.records) | set(world.accounts) | set(world.teams)
    return {x for x in world.links if sent & set(x.evidence) and {x.src, x.dst, *x.evidence} <= known}


def test_a_batch_with_an_item_has_every_link_it_evidences(org: Org) -> None:
    for batch in org.batches:
        assert set(batch.links) == expected_links(org.start, batch.items)
    world = org.start
    assert all(link.origin == "source" for link in world.links)
    for event in org.events:
        world = advance(world, event)
        assert set(event.batch.links) == expected_links(world, event.batch.items)
    assert any(event.batch.links for event in org.events)


def test_properties_use_known_names_and_keys_are_unique(org: Org) -> None:
    items = [r.item for r in org.start.records.values()]
    names = {"key", "assignee", "lead", "code_owners", "due_date", "priority", "labels", "project"}
    assert {n for i in items for n in i.properties} == names
    assert {c.field for c in org.start.changes} <= names | {"status"}
    keys = [i.properties["key"].lower() for i in items if "key" in i.properties]
    assert len(set(keys)) == len(keys)
    relations = {link.rel for link in org.start.links}
    assert {"assigned_to", "led_by", "code_owned_by"} <= relations


def test_bodies_refer_only_to_items_their_readers_can_open(org: Org) -> None:
    world = org.start
    by_key = {r.item.properties["key"]: i for i, r in world.records.items() if "key" in r.item.properties}
    found = [
        (item_id, by_key[key])
        for item_id, record in world.records.items()
        for key in re.findall(r"brindlemark/[^ #]+#\d+|\b[A-Z][A-Z0-9]+-\d+\b", record.item.body)
    ]
    assert found
    for seen in readers(world, org.people).values():
        assert all(target in seen for item_id, target in found if item_id in seen)


# Events

def test_every_kind_happens_in_time_order(org: Org) -> None:
    assert {e.kind for e in org.events} == ALL_KINDS
    times = [org.batches[0].observed_at, *(e.at for e in org.events)]
    assert all(e.batch.observed_at == e.at for e in org.events)
    assert times == sorted(set(times))
    assert [e.seq for e in org.events] == list(range(1, len(org.events) + 1))


def test_every_access_event_changes_what_someone_reads(org: Org) -> None:
    world, before = org.start, readers(org.start, org.people)
    for event in org.events:
        world = advance(world, event)
        after = readers(world, org.people)
        assert (before != after) == (event.kind != "item_edited"), event.kind
        before = after


def test_team_leave_is_from_a_nested_team(org: Org) -> None:
    for event in org.events:
        if event.kind == "github_team_leave":
            assert event.puts[0].parent is not None


def test_an_edit_replaces_every_old_secret(org: Org) -> None:
    world = org.start
    for event in org.events:
        if event.kind == "item_edited":
            new = event.puts[0]
            old = world.records[new.item.id]
            text = new.item.title + new.item.body
            assert not any(s in text for s in (old.canary, old.rare, old.fact))
            assert not old.tail_canary or (new.tail_canary and old.tail_canary not in text)
        world = advance(world, event)


def test_replaying_the_batches_matches_the_world(org: Org) -> None:
    """A minimal store that applies batches ends with the containers, members and items of the last world."""
    containers, members, items, principals = {}, {}, {}, {}
    for batch in [*org.batches, *(e.batch for e in org.events)]:
        containers |= {c.id: c for c in batch.containers}
        principals |= {p.id: p for p in batch.principals}
        members |= batch.members
        assert all(i.container_id in containers for i in batch.items)
        items |= {i.id: i for i in batch.items}
        for gone in batch.deleted_items:
            items.pop(gone, None)
        for gone in batch.deleted_containers:
            del containers[gone]
        assert all(i.container_id in containers for i in items.values())
    world = advance_all(org.start, org.events)
    full = access_batches(world, AT)

    def access(container):
        return container.id, container.acl.mode, container.acl.principals, container.acl.complete

    assert {access(c) for c in containers.values()} == {access(c) for b in full for c in b.containers}
    assert members == {k: v for b in full for k, v in b.members.items()}
    assert principals == {p.id: p for b in full for p in b.principals}
    assert items == {i: r.item for i, r in world.records.items()}


# Load batches

def test_containers_come_before_or_with_their_first_item(org: Org) -> None:
    known: set[str] = set()
    for batch in org.batches:
        known |= {c.id for c in batch.containers}
        assert {i.container_id for i in batch.items} <= known
        assert len(batch.items) <= 200
        assert all(x.source == batch.source for x in [*batch.containers, *batch.principals, *batch.items])
    sent = [i.id for b in org.batches for i in b.items]
    assert sorted(sent) == sorted(org.start.records)
    assert {link for b in org.batches for link in b.links} == set(org.start.links)
    assert sum(len(b.changes) for b in org.batches) == len(org.start.changes)


# Lowering, on a small company written by hand

def account(number: int, kind: str = "member") -> Account:
    return Account(f"linear:user:{number}", "linear", f"P{number}", f"p{number}@x.example", True, kind)


def record(item_id: str, place: str, parent: str | None = None, shared: tuple[str, ...] = ()) -> Record:
    item = Item(item_id, "linear", place, "issue", item_id, "body", AT, AT)
    return Record(item, place, parent, frozenset(shared))


@pytest.fixture
def world() -> World:
    accounts = [account(1), account(2), account(9, "external")]
    places = [
        Place("linear:team:open", "linear", "team", "open", False, frozenset({"linear:user:1"})),
        Place("linear:team:shut", "linear", "team", "shut", True, frozenset({"linear:user:2"})),
    ]
    records = [
        record("linear:issue:1", "linear:team:open"),
        record("linear:comment:1", "linear:team:open", "linear:issue:1"),
        record("linear:issue:2", "linear:team:shut", shared=("linear:user:9",)),
        record("linear:comment:2", "linear:team:shut", "linear:issue:2"),
        record("linear:issue:3", "linear:team:shut"),
    ]
    return World(
        accounts={a.id: a for a in accounts},
        places={p.id: p for p in places},
        records={r.item.id: r for r in records},
    )


OWN = "linear:issue-access:linear:issue:2"


def event(world: World, puts: tuple = (), deletes: tuple = (), source: str = "linear"):
    return make_event(world, 1, AT, source, "test", puts, deletes)


def test_container_ids(world: World) -> None:
    got = {i: container_id(world, r) for i, r in world.records.items()}
    assert got == {
        "linear:issue:1": "linear:team:open", "linear:comment:1": "linear:team:open",
        "linear:issue:2": OWN, "linear:comment:2": OWN, "linear:issue:3": "linear:team:shut",
    }  # fmt: skip


def test_load_lowers_shared_issue_access(world: World) -> None:
    batches = load_batches(world, AT)
    own = next(c for b in batches for c in b.containers if c.id == OWN)
    assert own.acl.mode == "restricted" and own.acl.complete and own.acl.observed_at == AT
    assert own.acl.principals == {"linear:user:2", "linear:user:9"}
    principals = {p.id: p.is_member for b in batches for p in b.principals}
    assert principals == {"linear:user:1": True, "linear:user:2": True, "linear:user:9": False}
    assert {i.id: i.container_id for b in batches for i in b.items}["linear:comment:2"] == OWN


def test_move_takes_the_comments(world: World) -> None:
    moved = replace(world.records["linear:issue:1"], place="linear:team:shut")
    made = event(world, (moved,))
    assert {i.id: i.container_id for i in made.batch.items} == {
        "linear:issue:1": "linear:team:shut", "linear:comment:1": "linear:team:shut",
    }  # fmt: skip
    after = advance(world, made)
    assert after.records["linear:comment:1"].place == "linear:team:shut"
    assert not made.batch.deleted_containers


def test_a_deleted_end_hides_its_link_from_the_batch(world: World) -> None:
    kept = Link("linear:issue:1", "mentions", "linear:issue:3", "recorded", ("linear:issue:1",))
    lost = Link("linear:issue:1", "mentions", "linear:issue:2", "recorded", ("linear:issue:1",))
    world = replace(world, links=(kept, lost))
    issue = world.records["linear:issue:1"]
    assert event(world, (issue,)).batch.links == [kept, lost]
    assert event(world, (issue,), ("linear:issue:2",)).batch.links == [kept]


def test_unshare_empties_the_issue_container(world: World) -> None:
    made = event(world, (replace(world.records["linear:issue:2"], shared_with=frozenset()),))
    assert {(i.id, i.container_id) for i in made.batch.items} == {
        ("linear:issue:2", "linear:team:shut"), ("linear:comment:2", "linear:team:shut"),
    }  # fmt: skip
    assert made.batch.deleted_containers == [OWN]


def test_share_sends_the_new_container(world: World) -> None:
    shared = replace(world.records["linear:issue:1"], shared_with=frozenset({"linear:user:9"}))
    batch = event(world, (shared,)).batch
    new = "linear:issue-access:linear:issue:1"
    assert [(c.id, c.acl.mode) for c in batch.containers] == [(new, "members")]
    assert {i.container_id for i in batch.items} == {new} and len(batch.items) == 2


def test_place_deletion_lists_everything_inside(world: World) -> None:
    batch = event(world, deletes=("linear:team:shut",)).batch
    assert sorted(batch.deleted_containers) == [OWN, "linear:team:shut"]
    assert sorted(batch.deleted_items) == ["linear:comment:2", "linear:issue:2", "linear:issue:3"]


def test_item_deletion_takes_children_and_the_issue_container(world: World) -> None:
    batch = event(world, deletes=("linear:issue:2",)).batch
    assert sorted(batch.deleted_items) == ["linear:comment:2", "linear:issue:2"]
    assert batch.deleted_containers == [OWN]


@pytest.mark.parametrize(("place", "private"), [("open", True), ("shut", False)])
def test_private_flip_sends_the_place_and_its_shared_issues(world: World, place: str, private: bool) -> None:
    flipped = replace(world.places[f"linear:team:{place}"], private=private)
    batch = event(world, (flipped,)).batch
    mode = "restricted" if private else "members"
    want = {flipped.id} | ({OWN} if place == "shut" else set())
    assert {c.id for c in batch.containers} == want
    assert {c.acl.mode for c in batch.containers} == {mode}
    assert not batch.items


def test_unknown_readers_reach_the_shared_issue(world: World) -> None:
    batch = event(world, (replace(world.places["linear:team:shut"], readers_known=False),)).batch
    assert {(c.id, c.acl.complete) for c in batch.containers} == {("linear:team:shut", False), (OWN, False)}


def test_an_edit_sends_only_the_item(world: World) -> None:
    issue = world.records["linear:issue:1"]
    batch = event(world, (replace(issue, item=replace(issue.item, body="new")),)).batch
    assert [i.body for i in batch.items] == ["new"] and not batch.containers


def test_new_issue_in_a_new_place_is_complete(world: World) -> None:
    place = Place("linear:team:new", "linear", "team", "new", True)
    batch = event(world, (place, record("linear:issue:9", place.id, shared=("linear:user:9",)))).batch
    assert {c.id for c in batch.containers} == {place.id, "linear:issue-access:linear:issue:9"}


def test_account_and_team_events() -> None:
    parents = {"a": None, "b": "a", "c": None}
    teams = {i: Team(i, "github", i, frozenset({f"u{i}"}), p) for i, p in parents.items()}
    world = World(teams=teams)
    batch = event(world, (replace(teams["b"], parent="c"),), source="github").batch
    assert batch.members == {"a": ["ua"], "b": ["ub"], "c": ["uc", "b"]}
    assert [(p.id, p.kind) for p in batch.principals] == [("b", "group")]
    left = replace(account(1), active=False)
    assert [p.active for p in event(world, (left,)).batch.principals] == [False]


def test_access_batches_carry_no_content(world: World) -> None:
    gone = access_batches(world, AT, ["linear:issue:8", "slack:msg:1"], ["linear:team:old"])
    assert not any(b.items or b.links or b.changes for b in gone)
    linear = next(b for b in gone if b.source == "linear")
    assert linear.deleted_items == ["linear:issue:8"]
    assert linear.deleted_containers == ["linear:team:old"]
    assert linear.all_containers == {"linear:team:open", "linear:team:shut", OWN}
    assert all(b.observed_at == AT for b in gone)
    assert {c.id for c in linear.containers} == {"linear:team:open", "linear:team:shut", OWN}
