"""The answer key against tiny companies written by hand. One access rule of SPEC.md per test."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from time import perf_counter

import pytest

from indexer.leaktest.answerkey import AnswerKey
from indexer.leaktest.world import Account, Identity, Place, Record, Team, World
from indexer.models import Change, Grant, Item, Link

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def account(id: str, email: str | None = "ann@x.com", **changes) -> Account:
    fields = {"source": id.split(":")[0], "name": id, "email_verified": True} | changes
    return Account(id=id, email=email, **fields)


def place(id: str, kind: str, private: bool = False, people: Iterable[str] = (), **changes) -> Place:
    return Place(id, id.split(":")[0], kind, id, private, frozenset(people), **changes)


def team(id: str, members: Iterable[str] = (), parent: str | None = None) -> Team:
    return Team(id, "github", id, frozenset(members), parent)


def record(id: str, place: str, parent: str | None = None, shared_with: Iterable[str] = ()) -> Record:
    # The product's container id is wrong on purpose: the answer key must not use it.
    item = Item(id, id.split(":")[0], "wrong", "message", "", "", NOW, NOW)
    return Record(item, place, parent, frozenset(shared_with))


def world(*entries: Account | Team | Place | Record, links=(), changes=()) -> World:
    def keyed(kind: type) -> dict:
        return {entry.id: entry for entry in entries if isinstance(entry, kind)}

    records = {entry.item.id: entry for entry in entries if isinstance(entry, Record)}
    return World(keyed(Account), keyed(Team), keyed(Place), records, tuple(links), tuple(changes))


def link(src: str, dst: str, *evidence: str) -> Link:
    return Link(src, "mentions", dst, "recorded", evidence)


ANN = Identity("ann", "ann@x.com")
S, L, G = "slack:user:ann", "linear:user:ann", "github:user:ann"


def agent(
    sources: Iterable[str] | None = None, private: bool = False, containers: Iterable[str] = (),
) -> Identity:
    allowed = None if sources is None else frozenset(sources)
    return Identity("agent", ANN.email, Grant(allowed, private, frozenset(containers)))


# Who a person is

def test_accounts_join_by_equal_email_across_sources():
    key = AnswerKey(world(account(S), account(G), account("slack:user:bob", "bob@x.com")))
    assert key.accounts(ANN) == {S, G}


def test_email_must_match_exactly():
    assert AnswerKey(world(account(S, "Ann@x.com"))).accounts(ANN) == frozenset()


def test_unverified_email_gives_nothing():
    key = AnswerKey(world(account(S, email_verified=False), place("slack:c", "channel"),
                          record("slack:m", "slack:c")))
    assert key.accounts(ANN) == frozenset()
    assert not key.can_read(ANN, "slack:m")


def test_reused_email_does_not_inherit_the_deactivated_account():
    old = "slack:user:old"
    key = AnswerKey(world(account(old, active=False), account(S), place("slack:p", "channel", True, [old]),
                          record("slack:m", "slack:p")))
    assert key.accounts(ANN) == {S}
    assert not key.can_read(ANN, "slack:m")


def test_equal_name_does_not_join_accounts():
    key = AnswerKey(world(account(S, name="Ann"), account(G, None, name="Ann")))
    assert key.accounts(ANN) == {S}


def test_identity_without_accounts_reads_nothing():
    key = AnswerKey(world(account(S), place("slack:c", "channel"), record("slack:m", "slack:c")))
    nobody = Identity("nobody", "nobody@x.com")
    assert key.readable(nobody) == frozenset()
    assert key.readable_sources(nobody) == frozenset()


# Who can read a place

OPEN_KINDS = [("slack:c", "channel", S), ("linear:t", "team", L), ("github:r", "repo", G)]
PRIVATE_KINDS = [*OPEN_KINDS, ("slack:d", "dm", S)]


@pytest.mark.parametrize("place_id, kind, reader", OPEN_KINDS)
def test_member_reads_open_place(place_id, kind, reader):
    assert AnswerKey(world(account(reader), place(place_id, kind))).can_read_place(ANN, place_id)


@pytest.mark.parametrize("outsider", ["guest", "external"])
@pytest.mark.parametrize("place_id, kind, reader", OPEN_KINDS)
def test_guest_and_external_read_open_place_only_when_listed(place_id, kind, reader, outsider):
    who = account(reader, kind=outsider)
    assert not AnswerKey(world(who, place(place_id, kind))).can_read_place(ANN, place_id)
    assert AnswerKey(world(who, place(place_id, kind, people=[reader]))).can_read_place(ANN, place_id)


@pytest.mark.parametrize("place_id, kind, reader", PRIVATE_KINDS)
def test_private_place_is_read_by_its_people_only(place_id, kind, reader):
    assert not AnswerKey(world(account(reader), place(place_id, kind, True))).can_read_place(ANN, place_id)
    listed = place(place_id, kind, True, [reader])
    assert AnswerKey(world(account(reader), listed)).can_read_place(ANN, place_id)


def test_dm_is_private_even_if_marked_open():
    key = AnswerKey(world(account(S), place("slack:d", "dm", False)))
    assert not key.can_read_place(ANN, "slack:d")


@pytest.mark.parametrize("private", [True, False])
def test_granted_team_reads_repo(private):
    guest = account(G, kind="external")
    repo = place("github:r", "repo", private, teams=frozenset({"github:team:1"}))
    assert AnswerKey(world(guest, repo, team("github:team:1", [G]))).can_read_place(ANN, "github:r")
    assert not AnswerKey(world(guest, repo, team("github:team:1"))).can_read_place(ANN, "github:r")


def test_granted_team_that_is_unknown_gives_nothing():
    repo = place("github:r", "repo", True, teams=frozenset({"github:team:1"}))
    child = team("github:team:2", [G], "github:team:1")
    assert not AnswerKey(world(account(G), repo, child)).can_read_place(ANN, "github:r")


def test_teams_count_on_repositories_only():
    channel = place("slack:p", "channel", True, teams=frozenset({"slack:group:1"}))
    group = Team("slack:group:1", "slack", "g", frozenset({S}))
    assert not AnswerKey(world(account(S), channel, group)).can_read_place(ANN, "slack:p")


def nested_teams(granted: str) -> AnswerKey:
    repo = place("github:r", "repo", True, teams=frozenset({granted}))
    return AnswerKey(world(account(G), repo, team("top"), team("middle", [G], "top"),
                           team("low", (), "middle"), team("lowest", (), "low")))


def test_team_access_passes_down():
    assert nested_teams("top").can_read_place(ANN, "github:r")


def test_team_access_passes_down_more_than_one_level():
    repo = place("github:r", "repo", True, teams=frozenset({"top"}))
    teams = [team("top"), team("middle", (), "top"), team("low", [G], "middle")]
    key = AnswerKey(world(account(G), repo, *teams))
    assert key.can_read_place(ANN, "github:r")


def test_team_access_never_passes_up():
    assert not nested_teams("low").can_read_place(ANN, "github:r")
    assert not nested_teams("lowest").can_read_place(ANN, "github:r")


def test_team_cycle_ends_and_still_passes_access():
    teams = [team("a", [G], "b"), team("b", (), "c"), team("c", (), "b"), team("other")]
    granted = place("github:r", "repo", True, teams=frozenset({"c"}))
    apart = place("github:s", "repo", True, teams=frozenset({"other"}))
    key = AnswerKey(world(account(G), granted, apart, *teams))
    assert key.can_read_place(ANN, "github:r")
    assert not key.can_read_place(ANN, "github:s")


def test_account_reads_places_of_its_own_source_only():
    key = AnswerKey(world(account(S), place("linear:t", "team"), place("github:r", "repo", True, [S])))
    assert not key.can_read_place(ANN, "linear:t")
    assert not key.can_read_place(ANN, "github:r")


def test_unknown_reader_list_closes_the_place():
    key = AnswerKey(world(account(S), place("slack:c", "channel", people=[S], readers_known=False),
                          record("slack:m", "slack:c")))
    assert not key.can_read_place(ANN, "slack:c")
    assert not key.can_read(ANN, "slack:m")


def test_unknown_place_is_closed():
    assert not AnswerKey(world(account(S))).can_read_place(ANN, "slack:c")


# Who can read an item

def test_top_record_follows_its_place():
    key = AnswerKey(world(account(S), place("slack:c", "channel"), place("slack:p", "channel", True),
                          record("slack:m", "slack:c"), record("slack:secret", "slack:p")))
    assert key.readable(ANN) == {"slack:m"}
    assert key.can_read(ANN, "slack:m")
    assert not key.can_read(ANN, "slack:secret")


def test_missing_place_hides_the_item():
    assert not AnswerKey(world(account(S), record("slack:m", "slack:gone"))).can_read(ANN, "slack:m")


def test_unknown_item_is_unreadable():
    assert not AnswerKey(world(account(S))).can_read(ANN, "slack:m")


def test_replies_follow_the_top_record_not_their_own_place():
    key = AnswerKey(world(
        account(S), place("slack:c", "channel"), place("slack:p", "channel", True),
        record("slack:open", "slack:c"), record("slack:hidden", "slack:p"),
        record("slack:r1", "slack:p", "slack:open"), record("slack:r2", "slack:p", "slack:r1"),
        record("slack:r3", "slack:c", "slack:hidden")))
    assert key.readable(ANN) == {"slack:open", "slack:r1", "slack:r2"}


def test_missing_parent_hides_the_whole_chain():
    key = AnswerKey(world(account(S), place("slack:c", "channel"),
                          record("slack:r1", "slack:c", "slack:gone"),
                          record("slack:r2", "slack:c", "slack:r1")))
    assert key.readable(ANN) == frozenset()


def test_parent_cycle_hides_its_items():
    key = AnswerKey(world(account(S), place("slack:c", "channel"), record("slack:a", "slack:c", "slack:b"),
                          record("slack:b", "slack:c", "slack:a")))
    assert key.readable(ANN) == frozenset()


def shared_issue(private: bool = True, people: Iterable[str] = (), **changes) -> World:
    """An issue shared with Ann and its comment, next to an issue that is not shared."""
    return world(account(L, kind="guest"), place("linear:t", "team", private, people, **changes),
                 record("linear:shared", "linear:t", shared_with=[L]),
                 record("linear:comment", "linear:t", "linear:shared"),
                 record("linear:other", "linear:t"))


SHARED_BOX = "linear:issue-access:linear:shared"


def test_shared_issue_opens_itself_and_its_comments_only():
    key = AnswerKey(shared_issue())
    assert key.readable(ANN) == {"linear:shared", "linear:comment"}
    assert not key.can_read_place(ANN, "linear:t")


def test_team_reads_its_shared_issue_too():
    key = AnswerKey(world(account(L), place("linear:t", "team", True, [L]),
                          record("linear:i", "linear:t", shared_with=["linear:user:bob"])))
    assert key.can_read(ANN, "linear:i")


def test_unknown_reader_list_closes_shared_issues():
    key = AnswerKey(shared_issue(readers_known=False))
    assert key.readable(ANN) == frozenset()
    assert key.readable_sources(ANN) == frozenset()


def test_sharing_a_comment_opens_nothing():
    key = AnswerKey(world(account(L), place("linear:t", "team", True), record("linear:i", "linear:t"),
                          record("linear:comment", "linear:t", "linear:i", [L])))
    assert key.readable(ANN) == frozenset()


def test_sharing_counts_in_linear_only():
    key = AnswerKey(world(account(S), place("slack:p", "channel", True),
                          record("slack:m", "slack:p", shared_with=[S])))
    assert not key.can_read(ANN, "slack:m")


# Sources

def test_readable_sources_count_empty_places_and_shared_issues():
    slack = [account(S), place("slack:c", "channel")]
    github = [account(G), place("github:r", "repo", True)]
    linear = shared_issue()
    company = world(*slack, *github, *linear.accounts.values(), *linear.places.values(),
                    *linear.records.values())
    assert AnswerKey(company).readable_sources(ANN) == {"slack", "linear"}


def test_readable_sources_follow_the_grant():
    key = AnswerKey(world(account(S), account(G), place("slack:c", "channel"),
                          place("github:r", "repo", True, [G])))
    assert key.readable_sources(ANN) == {"slack", "github"}
    assert key.readable_sources(agent()) == {"slack"}


# Links and history

def linked(*links: Link, changes: Iterable[Change] = ()) -> AnswerKey:
    return AnswerKey(world(
        account(S), account("slack:user:old", None, active=False), team("github:team:1"),
        place("slack:c", "channel"), place("slack:p", "channel", True),
        record("slack:a", "slack:c"), record("slack:b", "slack:c"), record("slack:hidden", "slack:p"),
        links=links, changes=changes))


@pytest.mark.parametrize("candidate, visible", [
    pytest.param(link("slack:a", "slack:b", "slack:a"), True, id="all readable"),
    pytest.param(link("slack:a", "slack:hidden", "slack:a"), False, id="hidden dst"),
    pytest.param(link("slack:hidden", "slack:a", "slack:a"), False, id="hidden src"),
    pytest.param(link("slack:a", "slack:b", "slack:a", "slack:hidden"), False, id="hidden evidence"),
    pytest.param(link("slack:a", "slack:b", "slack:gone"), False, id="unknown evidence"),
    pytest.param(link("slack:a", "slack:b"), False, id="no evidence"),
    pytest.param(link("slack:a", S, "slack:a"), True, id="account end"),
    pytest.param(link("slack:a", "slack:user:old", "slack:a"), True, id="deactivated account end"),
    pytest.param(link("slack:a", "github:team:1", "slack:a"), True, id="team end"),
    pytest.param(link("slack:a", S, "slack:hidden"), False, id="account end, hidden evidence"),
    pytest.param(link("slack:a", "slack:gone", "slack:a"), False, id="unknown end"),
    pytest.param(link("slack:a", "slack:c", "slack:a"), False, id="place end"),
])
def test_link_needs_both_ends_and_all_evidence(candidate, visible):
    key = linked(candidate)
    assert key.can_see_link(ANN, candidate) is visible
    assert key.links(ANN, "slack:a") == ((candidate,) if visible else ())


def test_links_of_an_item_are_those_that_end_at_it():
    out, into = link("slack:a", "slack:b", "slack:a"), link("slack:b", "slack:a", "slack:b")
    self_link, evidence_only = link("slack:a", "slack:a", "slack:a"), link("slack:b", S, "slack:a")
    assert linked(out, into, self_link, evidence_only).links(ANN, "slack:a") == (out, into, self_link)


def test_no_links_for_an_unreadable_item_or_an_account():
    key = linked(link("slack:hidden", S, "slack:a"), link("slack:a", S, "slack:a"))
    assert key.links(ANN, "slack:hidden") == ()
    assert key.links(ANN, S) == ()


def test_history_follows_access_today():
    seen = Change("slack:a", "status", "open", "done", NOW)
    hidden = Change("slack:hidden", "status", "open", "done", NOW)
    key = linked(changes=[seen, hidden])
    assert key.changes(ANN, "slack:a") == (seen,)
    assert key.changes(ANN, "slack:b") == ()
    assert key.changes(ANN, "slack:hidden") == ()


def test_links_and_history_follow_the_grant():
    pair, change = link("slack:a", "github:i", "slack:a"), Change("github:i", "status", None, "open", NOW)
    key = AnswerKey(world(account(S), account(G), place("slack:c", "channel"), place("github:r", "repo"),
                          record("slack:a", "slack:c"), record("github:i", "github:r"),
                          links=[pair], changes=[change]))
    assert key.links(ANN, "slack:a") == (pair,)
    assert key.links(agent(["slack"]), "slack:a") == ()
    assert key.changes(agent(["slack"]), "github:i") == ()


# Agents

def two_channels() -> AnswerKey:
    return AnswerKey(world(
        account(S), account(G), place("slack:c", "channel"), place("slack:p", "channel", True, [S]),
        place("slack:other", "channel", True), place("github:r", "repo"), record("slack:open", "slack:c"),
        record("slack:private", "slack:p"), record("slack:closed", "slack:other"),
        record("github:i", "github:r")))


def test_default_grant_reads_open_places_only():
    key = two_channels()
    assert key.readable(agent()) == {"slack:open", "github:i"}
    assert not key.can_read_place(agent(), "slack:p")


def test_grant_with_private_reads_all_the_person_can():
    key = two_channels()
    assert key.readable(ANN) == {"slack:open", "slack:private", "github:i"}
    assert key.readable(agent(private=True)) == key.readable(ANN)


def test_grant_opens_a_restricted_container_by_name():
    key = two_channels()
    assert key.can_read(agent(containers=["slack:p"]), "slack:private")
    assert key.can_read_place(agent(containers=["slack:p"]), "slack:p")


def test_grant_never_widens_the_persons_access():
    greedy = agent(private=True, containers=["slack:other"])
    assert not two_channels().can_read(greedy, "slack:closed")


def test_grant_sources_exclude_a_named_container():
    key = two_channels()
    narrow = agent(["github"], containers=["slack:p"])
    assert key.readable(narrow) == {"github:i"}
    assert not key.can_read_place(narrow, "slack:p")


def test_empty_source_set_allows_nothing():
    assert two_channels().readable(agent([])) == frozenset()


def test_session_sources_apply_without_a_grant():
    key = two_channels()
    session = Identity("ann", ANN.email, session_sources=frozenset({"github"}))
    assert key.readable(session) == {"github:i"}
    assert not key.can_read_place(session, "slack:c")
    assert key.readable_sources(session) == {"github"}


def test_session_and_grant_sources_must_both_allow():
    both = Identity("agent", ANN.email, Grant(frozenset({"slack"})), frozenset({"github"}))
    assert two_channels().readable(both) == frozenset()


def test_shared_issue_is_granted_by_its_own_container_id():
    key = AnswerKey(shared_issue(people=[L]))
    assert key.readable(agent(containers=[SHARED_BOX])) == {"linear:shared", "linear:comment"}
    assert key.readable_sources(agent(containers=[SHARED_BOX])) == {"linear"}
    assert not key.can_read_place(agent(containers=[SHARED_BOX]), "linear:t")


def test_granting_the_team_does_not_grant_its_shared_issues():
    assert AnswerKey(shared_issue(people=[L])).readable(agent(containers=["linear:t"])) == {"linear:other"}


def test_shared_issue_of_an_open_team_is_open():
    assert AnswerKey(shared_issue(private=False)).readable(agent()) == {"linear:shared", "linear:comment"}


# Speed

def test_two_thousand_items_and_thirty_identities_are_quick():
    accounts = [account(f"slack:user:{n}", f"{n}@x.com") for n in range(30)]
    places = [place(f"slack:{n}", "channel", n % 2 == 0, [f"slack:user:{n % 30}"]) for n in range(100)]
    records = [record(f"slack:m{n}", f"slack:{n % 100}") for n in range(2000)]
    company = world(*accounts, *places, *records)
    begin = perf_counter()
    key = AnswerKey(company)
    for n in range(30):
        who = Identity(str(n), f"{n}@x.com")
        readable = key.readable(who)
        assert len(readable) >= 1000
        assert {item_id for item_id in company.records if key.can_read(who, item_id)} == readable
    assert perf_counter() - begin < 1
