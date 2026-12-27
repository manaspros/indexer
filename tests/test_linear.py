from __future__ import annotations

import json
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from connector_store import MiniStore

from indexer.connectors.http import HttpError
from indexer.connectors.linear import LinearConnector
from indexer.models import AdminRules, Caller, Grant, Item
from indexer.ports import Unfinished
from indexer.store import SqliteStore

sys.path.insert(0, str(Path(__file__).parent / "fixtures" / "linear"))
from fake_linear import Workspace  # noqa: E402

TEAM, PROJECT, OWN = "linear:team:{}", "linear:project:{}", "linear:shared_issue:{}"
DOC = "linear:document:d1"


class Clock:
    now = 1_780_000_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def later(self, minutes: float) -> None:
        self.now += minutes * 60


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ws(clock) -> Workspace:
    """ann is in the public team, bob in the private one, cat in neither, gus a guest in the public team."""
    w = Workspace(clock)
    for name in ("ann", "bob", "cat"):
        w.user(name)
    w.user("gus", guest=True)
    w.user("bot", app=True)
    w.user("old", active=False)
    w.team("eng", "public", ["ann", "gus"])
    w.team("sec", "private", ["bob"])
    w.issue("i1", "eng", assignee="ann", description="Payments fail")
    w.issue("i2", "sec", description="CANARY breach")
    w.comment("c1", "I can reproduce it", issue="i1")
    w.comment("c2", "CANARY details", "bob", issue="i2")
    clock.later(60)
    return w


@pytest.fixture
def linear(ws, clock) -> LinearConnector:
    return connect(ws, clock)


def connect(ws, clock, token="lin_api_x") -> LinearConnector:
    client = httpx.Client(transport=httpx.MockTransport(ws))
    return LinearConnector(token, client, now=clock.time, sleep=clock.sleep)


def user(name: str) -> str:
    return f"linear:user:{name}"


def iid(name: str) -> str:
    return f"linear:issue:{name}"


def cid(name: str) -> str:
    return f"linear:comment:{name}"


def resync(linear, store, clock, minutes=30) -> MiniStore:
    clock.later(minutes)
    return store.run(linear.sync(store.cursor, store.incarnation))


def full(linear) -> MiniStore:
    store = MiniStore()
    return store.run(linear.sync(None, store.incarnation))


def applied(linear, store) -> list:
    """The batches of one sync, each applied before the next is asked for."""
    batches = []
    for batch in linear.sync(store.cursor, store.incarnation):
        store.apply(batch)
        batches.append(batch)
    return batches


def item(store, id) -> Item:
    return store.items[id]


# Readers

def test_public_team_is_open_to_members_and_private_team_only_to_its_own(linear):
    s = full(linear)
    assert {iid("i1"), cid("c1")} <= s.visible(user("cat"))
    assert iid("i2") not in s.visible(user("cat")) and cid("c2") not in s.visible(user("ann"))
    assert {iid("i2"), cid("c2")} <= s.visible(user("bob"))
    assert "CANARY" not in s.visible_text(user("ann"))


def test_guests_open_only_the_teams_they_belong_to(ws, linear):
    ws.team("ops", "public", ["ann"])
    ws.issue("i3", "ops")
    s = full(linear)
    assert iid("i1") in s.visible(user("gus")) and iid("i3") not in s.visible(user("gus"))


def test_people_records(linear):
    s = full(linear)
    ann, gus, bot, old = (s.principals[user(n)] for n in ("ann", "gus", "bot", "old"))
    assert (ann.email, ann.email_verified, ann.is_member) == ("ann@acme.test", True, True)
    assert not gus.is_member and not bot.is_member and not bot.email_verified
    assert not old.active and s.visible(user("old")) == set()


def test_restricted_or_unknown_visibility_means_direct_members_only(ws, linear):
    ws.team("sub", "restricted", ["ann"])
    ws.team("new", "something-new", ["ann"])
    ws.issue("i3", "sub")
    ws.issue("i4", "new")
    s = full(linear)
    assert {iid("i3"), iid("i4")} <= s.visible(user("ann"))
    assert not {iid("i3"), iid("i4")} & (s.visible(user("bob")) | s.visible(user("cat")))


def test_a_member_list_that_cannot_be_read_closes_the_team(ws, linear):
    ws.broken.add("TeamMembers:sec")
    s = full(linear)
    assert s.members["linear:team:sec:members"] is None
    assert not s.containers[TEAM.format("sec")].acl.complete
    assert s.visible(user("bob")) & {iid("i2")} == set() and iid("i1") in s.visible(user("ann"))


def test_a_member_list_that_fails_on_its_second_page_closes_the_team(ws, clock):
    ws.page_limit = 1
    linear = connect(ws, clock)
    ws.team("sec", "private", ["bob", "cat"])
    real = ws._page

    def fail_late(kind, values, args, inner):
        if kind == "User" and args.get("after") and "bob" in values:
            from fake_linear import Refused
            raise Refused("x")
        return real(kind, values, args, inner)

    ws._page = fail_late
    s = MiniStore()
    with pytest.raises(Unfinished, match="members of team sec"):
        s.run(linear.access(sweep=False))
    assert s.members["linear:team:sec:members"] is None
    assert not s.containers[TEAM.format("sec")].acl.complete


def test_long_member_lists_are_read_to_the_end(ws, linear):
    ws.page_limit = 2
    ws.team("sec", "private", ["ann", "bob", "cat"])
    s = full(linear)
    assert sorted(s.members["linear:team:sec:members"]) == [user("ann"), user("bob"), user("cat")]


def test_a_public_team_going_private_closes_before_any_new_content(ws, linear, clock):
    s = full(linear)
    ws.team("eng", "private", ["ann"])
    clock.later(30)
    first = next(iter(linear.sync(s.cursor, s.incarnation)))
    assert not first.items
    s.apply(first)
    assert iid("i1") not in s.visible(user("cat")) and iid("i1") in s.visible(user("ann"))


def test_access_alone_removes_a_person_who_left_a_team(ws, linear, clock):
    s = full(linear)
    ws.team("sec", "private", [])
    before = clock.now
    clock.later(5)
    batches = list(linear.access(sweep=False))
    assert all(not b.items and b.cursor is None and not b.scans for b in batches)
    assert s.run(batches).visible(user("bob")) & {iid("i2"), cid("c2")} == set()
    # Every reader list carries the time the team list was asked for, never a later one.
    assert len({c.acl.observed_at for c in s.containers.values()}) == 1
    assert before < s.containers[TEAM.format("sec")].acl.observed_at.timestamp() < clock.now


def test_a_team_the_key_can_no_longer_see_is_deleted_and_returns_in_full(ws, linear, clock):
    s = full(linear)
    ws.hidden.add("sec")
    resync(linear, s, clock, 600)
    assert TEAM.format("sec") not in s.containers and iid("i2") not in s.items and cid("c2") not in s.items
    ws.hidden.clear()
    resync(linear, s, clock, 600)
    assert {iid("i2"), cid("c2")} <= s.visible(user("bob"))


def test_containers_lost_and_returned_between_syncs_get_their_old_content_again(ws, clock):
    ws.team("ops", "private", ["cat"])
    ws.project("p1", ["ops"])
    ws.update("u1", "p1", "fine")
    ws.document("d1", project="p1")
    ws.share("i2", "cat")
    s = full(connect(ws, clock))
    before = set(s.items)
    clock.later(600)
    ws.share("i2")
    ws.hidden |= {"sec", "ops"}
    ws.projects["p1"]["trashed"] = True
    s.run(connect(ws, clock).access(sweep=False))
    assert not {iid("i2"), cid("c2"), "linear:project_item:p1", "linear:document:d1"} & set(s.items)
    ws.share("i2", "cat")
    ws.hidden.clear()
    ws.projects["p1"]["trashed"] = None
    clock.later(600)
    s.run(connect(ws, clock).access(sweep=False))
    resync(connect(ws, clock), s, clock, 600)
    assert set(s.items) == before and {iid("i2"), cid("c2")} <= s.visible(user("cat"))
    quiet = applied(connect(ws, clock), s)
    assert not [i for b in quiet for i in b.items]


@pytest.mark.parametrize("waits", ["sync", "sweep"])
def test_the_light_check_finishes_while_something_else_waits_for_its_budget(ws, clock, waits):
    waiting, go_on = threading.Event(), threading.Event()

    def sleep(seconds: float) -> None:
        waiting.set()
        assert go_on.wait(20)
        ws.headers = {}
        clock.sleep(seconds)

    linear = LinearConnector("lin_api_x", httpx.Client(transport=httpx.MockTransport(ws)),
                             now=clock.time, sleep=sleep)
    s = full(linear)
    ws.headers = {"X-RateLimit-Requests-Limit": "2500", "X-RateLimit-Requests-Remaining": "125",
                  "X-RateLimit-Requests-Reset": str(int((clock.now + 900) * 1000))}
    clock.later(5)
    done: list = []
    slow = linear.sync(s.cursor, s.incarnation) if waits == "sync" else linear.access()
    thread = threading.Thread(target=lambda: done.extend(slow), daemon=True)
    thread.start()
    try:
        assert waiting.wait(20)
        ws.team("sec", "private", [])
        s.run(linear.access(sweep=False))
        assert iid("i2") not in s.visible(user("bob")) and thread.is_alive()
    finally:
        go_on.set()
        thread.join(20)
    assert done and not thread.is_alive()


# Shared issues

def test_an_issue_shared_from_a_private_team_opens_only_that_issue(ws, linear):
    ws.project("p1", ["sec"], name="CANARY project")
    ws.issue("i3", "sec", project="p1", title="Fix this")
    ws.comment("c3", "please look", "bob", issue="i3")
    ws.share("i3", "cat")
    s = full(linear)
    assert s.visible(user("cat")) == {iid("i1"), cid("c1"), iid("i3"), cid("c3")}
    assert {iid("i3"), iid("i2")} <= s.visible(user("bob")) and iid("i3") not in s.visible(user("ann"))
    assert "CANARY" not in s.visible_text(user("cat")) and "Team sec" not in s.visible_text(user("cat"))
    assert not any(rel == "part_of" for _, rel, _ in s.visible_links(user("cat")))


def test_sharing_and_unsharing_later_moves_the_issue_with_its_comments(ws, linear, clock):
    s = full(linear)
    ws.share("i2", "cat")
    resync(linear, s, clock)
    assert {iid("i2"), cid("c2")} <= s.visible(user("cat"))
    ws.share("i2")
    resync(linear, s, clock)
    assert not {iid("i2"), cid("c2")} & s.visible(user("cat"))
    assert {iid("i2"), cid("c2")} <= s.visible(user("bob"))
    assert OWN.format("i2") not in s.containers


def test_access_alone_ends_a_share(ws, linear, clock):
    ws.share("i2", "cat")
    s = full(linear)
    ws.share("i2")
    clock.later(5)
    s.run(linear.access(sweep=False))
    assert iid("i2") not in s.visible(user("cat"))
    ws.share("i2", "cat")
    resync(linear, s, clock)
    assert {iid("i2"), cid("c2")} <= s.visible(user("cat"))


def test_a_share_list_shorter_than_its_count_is_incomplete(ws, linear):
    ws.share("i2", "cat", count=2)
    s = full(linear)
    assert not s.containers[OWN.format("i2")].acl.complete
    assert iid("i2") not in s.visible(user("cat")) | s.visible(user("bob"))


@pytest.mark.parametrize("restart", [False, True])
def test_while_the_list_of_shared_issues_fails_they_are_closed_but_kept(ws, linear, clock, restart):
    ws.share("i2", "cat")
    s = full(linear)
    ws.broken.add("SharedIssues")
    clock.later(30)
    ws.issue("i2", "sec", description="CANARY edited")
    if restart:
        linear = connect(ws, clock)
    resync(linear, s, clock)
    with pytest.raises(Unfinished, match="shared issues"):
        s.run(linear.access())
    assert not s.containers[OWN.format("i2")].acl.complete
    assert {iid("i2"), cid("c2")} <= set(s.items)
    assert not {iid("i2"), cid("c2")} & (s.visible(user("cat")) | s.visible(user("bob")))
    ws.broken.clear()
    resync(linear, s, clock)
    assert {iid("i2"), cid("c2")} <= s.visible(user("cat"))


def test_access_closes_what_it_can_and_then_reports_the_failure(ws, linear, clock):
    ws.team("ops", "private", ["cat"])
    ws.issue("i3", "ops")
    ws.project("p1", ["eng"])
    ws.share("i2", "cat")
    s = full(linear)
    ws.broken |= {"SharedIssues", "TeamMembers:eng"}
    ws.hidden.add("ops")
    ws.projects["p1"]["trashed"] = True
    clock.later(5)
    with pytest.raises(Unfinished, match="shared issues.*") as e:
        s.run(linear.access(sweep=False))
    assert "members of team eng" in str(e.value)
    assert s.visible(user("cat")) == set() and "linear:project_item:p1" not in s.items
    assert TEAM.format("ops") not in s.containers and not s.containers[TEAM.format("eng")].acl.complete
    ws.broken.clear()
    ws.hidden.clear()
    resync(linear, s, clock)
    assert {iid("i1"), iid("i2"), iid("i3")} <= s.visible(user("cat"))


def test_a_failed_project_list_still_sends_the_teams_and_deletes_nothing(ws, linear, clock):
    ws.project("p1", ["eng"])
    s = full(linear)
    ws.broken.add("ProjectTeams")
    for bob_is_member, run in ((["bob"], lambda: linear.access()),
                               ([], lambda: linear.sync(s.cursor, s.incarnation))):
        ws.team("sec", "private", bob_is_member)
        clock.later(5)
        before = set(s.items)
        with pytest.raises(Unfinished):
            s.run(run())
        assert set(s.items) == before
        assert (iid("i2") in s.visible(user("bob"))) == bool(bob_is_member)


def test_a_failed_project_list_does_not_stop_the_check_of_shared_issues(ws, linear, clock):
    ws.share("i2", "cat", "gus")
    s = full(linear)
    ws.share("i2", "gus")
    ws.broken.add("ProjectTeams")
    clock.later(5)
    with pytest.raises(Unfinished):
        s.run(linear.access())
    assert iid("i2") not in s.visible(user("cat")) and iid("i2") in s.visible(user("gus"))


def test_a_team_list_that_fails_halfway_still_closes_the_teams_it_read(ws, linear, clock):
    s = full(linear)
    ws.page_limit = 1
    ws.team("eng", "private", [])
    ws.team("sec", "private", [])

    def halfway(request: httpx.Request) -> httpx.Response:
        answer = ws(request)
        name, variables = ws.calls[-1]
        return httpx.Response(400) if name == "Teams" and variables.get("after") else answer

    clock.later(5)
    with pytest.raises(Unfinished, match="teams"):
        s.run(connect(halfway, clock).access())
    closed = [iid("i1") not in s.visible(user("ann")), iid("i2") not in s.visible(user("bob"))]
    assert sorted(closed) == [False, True] and {iid("i1"), iid("i2")} <= set(s.items)


@pytest.mark.parametrize("deactivated", [True, False])
def test_people_who_leave_the_workspace_lose_everything(ws, linear, clock, tmp_path, deactivated):
    """Linear lists deactivated people. Someone it no longer lists keeps member access for a day at most."""
    ws.share("i2", "ann")
    ws.team("ops", "private", ["ann"])
    clock.later(5)
    store = SqliteStore(tmp_path / "s.db", clock=lambda: datetime.fromtimestamp(clock.now, UTC))
    with closing(store) as real:
        def check() -> set[str]:
            for batch in connect(ws, clock).access(sweep=False):
                real.apply(batch)
            person = real.person_of(user("ann")) or real.add_person("ann", "ann@people.test")
            real.link_person(person, user("ann"))
            return set(real.resolve_scope(Caller(person, Grant(private=True))).containers)

        assert {TEAM.format("eng"), TEAM.format("ops"), OWN.format("i2")} <= check()
        ws.team("eng", "public", [])
        ws.team("ops", "private", [])
        ws.share("i2", "gus")
        if deactivated:
            ws.users["ann"]["active"] = False
        else:
            del ws.users["ann"]
        clock.later(5)
        assert check() == (set() if deactivated else {TEAM.format("eng"), "linear:workspace"})
        clock.later(24 * 60)
        assert check() == set()


def test_a_sweep_keeps_a_shared_issue_where_the_sync_put_it(ws, linear, clock):
    ws.share("i2", "cat")
    batches = list(linear.sync(None, lambda _: None))
    listed = {x.thread_id: x.ids for b in batches for x in b.scans}
    assert listed[iid("i2")] == {iid("i2"), cid("c2")}      # the issue's own list names the issue too
    s = MiniStore().run(batches)
    clock.later(5)
    s.run(linear.access())
    assert {iid("i2"), cid("c2")} <= s.visible(user("cat"))


def test_a_share_that_ends_between_a_sweep_and_the_next_sync_loses_nothing(ws, linear, clock):
    s = full(linear)
    clock.later(600)
    ws.share("i2", "cat")
    s.run(linear.access())
    assert {iid("i2"), cid("c2")} <= s.visible(user("bob"))
    assert iid("i2") not in s.visible(user("cat"))      # the next sync moves it
    ws.share("i2")
    resync(linear, s, clock)
    assert {iid("i2"), cid("c2")} <= s.visible(user("bob"))


def test_a_slow_older_run_never_reopens_what_a_newer_one_closed(ws, linear, clock):
    ws.project("p1", ["eng", "sec"])
    ws.share("i1", "gus")
    s = full(linear)
    clock.later(5)
    newer: list = []

    def slow(request: httpx.Request) -> httpx.Response:
        answer = ws(request)
        if ws.calls[-1][0] == "TeamMembers" and not newer:
            ws.team("eng", "private", ["ann"])
            ws.team("ops", "public", [])
            clock.later(1)
            newer.extend(connect(ws, clock).access(sweep=False))
            clock.later(1)
        return answer

    older = list(connect(slow, clock).access(sweep=False))
    s.run(newer)
    for batch in older:         # only the real store compares times
        s.real.apply(batch)
    open_to_cat = s.scope(user("cat")).containers
    assert not {TEAM.format("eng"), PROJECT.format("p1"), OWN.format("i1")} & open_to_cat
    assert TEAM.format("ops") in open_to_cat        # nor does it delete what it was too early to see


# Projects and documents

@pytest.fixture
def mixed(ws) -> Workspace:
    """A project of a public and a private team. The private half is a secret."""
    ws.teams["sec"]["name"] = "CANARY team"
    ws.project("p1", ["eng", "sec"], lead="ann", description="Faster checkout", content="Overview")
    ws.issue("i3", "eng", project="p1")
    ws.issue("i4", "sec", project="p1", title="CANARY hidden work")
    ws.update("u1", "p1", "On track")
    ws.comment("c3", "good", projectUpdate="u1")
    ws.comment("c4", "agreed", project="p1")
    return ws


def test_a_project_of_public_and_private_teams_does_not_show_the_private_part(mixed, linear):
    s = full(linear)
    seen = s.visible(user("cat"))
    assert {"linear:project_item:p1", "linear:project_update:u1", cid("c3"), cid("c4"), iid("i3")} <= seen
    assert iid("i4") not in seen
    text = s.visible_text(user("cat"))
    assert "CANARY" not in text and "SEC" not in text and "team:sec" not in text
    assert (iid("i4"), "part_of", "linear:project_item:p1") not in s.visible_links(user("cat"))
    assert (iid("i4"), "part_of", "linear:project_item:p1") in s.visible_links(user("bob"))
    assert "linear:project_item:p1" in s.visible(user("gus"))


def test_queries_never_ask_for_project_totals_or_generated_summaries(mixed, linear):
    full(linear)
    text = " ".join(mixed.queries.values())
    for field in ("progress", "scope", "CountHistory", "diffMarkdown", "shortSummary", "entries"):
        assert field not in text


def test_removing_the_public_team_makes_the_project_private(mixed, linear, clock):
    s = full(linear)
    mixed.project("p1", ["sec"])
    clock.later(5)
    s.run(linear.access(sweep=False))
    assert "linear:project_item:p1" not in s.visible(user("cat"))
    assert {"linear:project_item:p1", "linear:project_update:u1"} <= s.visible(user("bob"))


def test_a_project_of_private_teams_does_not_name_them(ws, linear):
    ws.team("hr", "private", ["cat"])
    ws.teams["sec"]["name"] = "CANARY"
    ws.project("p1", ["sec", "hr"])
    s = full(linear)
    assert "linear:project_item:p1" in s.visible(user("cat"))
    assert "CANARY" not in s.visible_text(user("cat"))


def test_documents_follow_their_parent_and_uncertain_ones_are_left_out(mixed, linear):
    d = "linear:document:{}".format
    mixed.document("team", team="sec")
    mixed.document("proj", project="p1")
    mixed.document("wide", isWorkspaceLevel=True)
    mixed.document("issue", issue="i2")
    mixed.document("mine", personalUser="ann")
    mixed.document("init", initiative={"id": "x"})
    mixed.document("lost")
    mixed.comment("c5", "note", documentContent={"document": "wide"})
    mixed.share("i2", "cat")
    s = full(linear)
    assert {d("proj"), d("wide"), cid("c5")} <= s.visible(user("cat"))
    assert {d("team"), d("issue")} <= s.visible(user("bob"))
    assert not {d("team"), d("issue")} & s.visible(user("cat"))
    assert not {d("mine"), d("init"), d("lost")} & set(s.items)
    assert d("wide") not in s.visible(user("gus"))


def test_a_document_made_personal_is_removed_with_its_comments(ws, linear, clock):
    ws.document("d1", team="eng")
    ws.comment("c5", "note", documentContent={"document": "d1"})
    s = full(linear)
    assert DOC in s.items and cid("c5") in s.items
    clock.later(600)
    ws.documents["d1"].update(team=None, personalUser="ann")        # updatedAt does not move
    resync(linear, s, clock)
    assert DOC not in s.items and cid("c5") not in s.items


def test_a_document_the_key_can_no_longer_see_goes_at_the_next_sync(ws, linear, clock):
    ws.document("d1", team="eng")
    ws.comment("c5", "note", documentContent={"document": "d1"})
    s = full(linear)
    ws.documents.clear()
    del ws.comments["c5"]
    resync(linear, s, clock, 600)
    assert DOC not in s.items and cid("c5") not in s.items


@pytest.fixture
def attached(ws, clock) -> Workspace:
    """A document on an issue and a page inside it, each with a comment. All old."""
    ws.document("d1", issue="i1")
    ws.document("d2", issue="i1", parentDocument="d1")
    ws.comment("c5", "note", documentContent={"document": "d1"})
    ws.comment("c6", "note", documentContent={"document": "d2"})
    clock.later(600)
    return ws


ATTACHED = {"linear:document:d1", "linear:document:d2", "linear:comment:c5", "linear:comment:c6"}


@pytest.mark.parametrize("sweep_first", [False, True])
def test_documents_and_their_comments_follow_an_issue_to_another_team(attached, linear, clock, sweep_first):
    s = full(linear)
    assert ATTACHED <= s.visible(user("cat"))
    clock.later(600)
    attached.issue("i1", "sec", identifier="SEC-1")
    if sweep_first:
        s.run(linear.access())
        assert not ATTACHED & set(s.items)
    resync(linear, s, clock)
    assert not ATTACHED & s.visible(user("cat")) and ATTACHED <= s.visible(user("bob"))
    clock.later(5)
    s.run(linear.access())
    assert ATTACHED <= s.visible(user("bob"))


def test_losing_the_list_of_people_still_closes_teams_and_is_reported(ws, linear, clock):
    s = full(linear)
    ws.broken.add("Users")
    ws.team("sec", "private", [])
    clock.later(5)
    with pytest.raises(Unfinished, match="people"):
        s.run(linear.access(sweep=False))
    assert iid("i2") not in s.visible(user("bob"))


def test_leaving_a_container_removes_the_thread_there_and_nothing_where_it_went(attached, linear, clock):
    s = full(linear)
    clock.later(600)
    attached.issue("i1", "sec")
    moved = list(linear.sync(s.cursor, s.incarnation))
    emptied = [x for b in moved for x in b.scans if not x.ids]
    assert {(x.container_id, x.thread_id) for x in emptied} == {
        (TEAM.format("eng"), "linear:document:d1"), (TEAM.format("eng"), "linear:document:d2")}
    s.run(moved)
    s.run(moved)        # the scans, applied again after the move, leave the new place alone
    assert ATTACHED <= s.visible(user("bob"))


def test_documents_return_when_their_issue_was_away_only_during_a_sweep(attached, linear, clock):
    s = full(linear)
    clock.later(600)
    attached.issue("i1", "sec")
    s.run(linear.access())
    clock.later(5)
    attached.issue("i1", "eng")
    resync(linear, s, clock)
    assert ATTACHED | {iid("i1"), cid("c1")} <= s.visible(user("cat"))


def test_a_page_returns_when_its_parent_was_away_only_during_a_sweep(ws, linear, clock):
    ws.document("d1", team="eng")
    ws.document("d2", team="eng", parentDocument="d1")
    clock.later(600)
    s = full(linear)
    clock.later(600)
    ws.document("d1", team="sec")
    ws.documents["d2"]["team"] = "sec"      # the page itself was not edited
    s.run(linear.access())
    ws.document("d1", team="eng")
    ws.documents["d2"]["team"] = "eng"
    resync(linear, s, clock)
    assert {"linear:document:d1", "linear:document:d2"} <= s.visible(user("cat"))


def test_documents_on_a_trashed_issue_go_and_come_back_with_it(attached, linear, clock):
    s = full(linear)
    clock.later(600)
    attached.issue("i1", "eng", trashed=True, archivedAt="2026-01-01T00:00:00.000Z")
    resync(linear, s, clock)
    assert not (ATTACHED | {iid("i1"), cid("c1")}) & set(s.items)
    s.run(linear.access())
    clock.later(600)
    attached.issue("i1", "eng", trashed=None, archivedAt=None)
    resync(linear, s, clock)
    assert ATTACHED | {iid("i1"), cid("c1")} <= s.visible(user("cat"))


def test_an_archived_update_goes_with_its_comments_and_comes_back(mixed, linear, clock):
    s = full(linear)
    gone = {"linear:project_update:u1", cid("c3")}
    clock.later(600)
    mixed.updates["u1"]["archivedAt"] = "2026-01-01T00:00:00.000Z"
    s.run(linear.access())
    assert not gone & set(s.items) and cid("c4") in s.items
    resync(linear, s, clock)
    assert not gone & set(s.items)
    mixed.updates["u1"]["archivedAt"] = None
    resync(linear, s, clock, 600)
    assert gone <= s.visible(user("cat"))


# Changes over time

def test_an_issue_moved_to_a_private_team_takes_its_comments_along(ws, linear, clock):
    s = full(linear)
    clock.later(5)
    ws.issue("i1", "sec", identifier="SEC-1")       # c1 itself is not touched
    resync(linear, s, clock)
    assert not {iid("i1"), cid("c1")} & s.visible(user("ann"))
    assert {iid("i1"), cid("c1")} <= s.visible(user("bob"))


def test_a_sync_reads_only_what_changed_with_an_overlap(ws, linear, clock):
    s = full(linear)
    clock.later(60)
    ws.comment("c9", "new words", issue="i1")
    clock.later(1)
    batches = applied(linear, s)
    assert {i.id for b in batches for i in b.items} == {cid("c9")}
    assert item(s, cid("c9")).thread_id == iid("i1")
    # Within the overlap it is read again, which changes nothing.
    clock.later(1)
    again = applied(linear, s)
    assert {i.id for b in again for i in b.items} == {cid("c9")}
    clock.later(60)
    resync(linear, s, clock)
    assert not [i for b in linear.sync(s.cursor, s.incarnation) for i in b.items]


def test_a_change_made_while_a_sync_runs_is_found_by_the_next(ws, linear, clock):
    s = MiniStore()
    for batch in linear.sync(None, s.incarnation):
        s.apply(batch)
        if any(i.id == iid("i1") for i in batch.items):
            clock.later(1)
            ws.issue("i1", "eng", title="Edited during the sync")
    clock.later(120)
    s.run(linear.sync(s.cursor, s.incarnation))
    assert item(s, iid("i1")).title == "Edited during the sync"


def test_a_crash_midway_resumes_where_it_stopped(ws, clock):
    for n in range(10, 160):
        clock.later(0.1)
        ws.issue(f"i{n}", "eng")
    whole = full(connect(ws, clock))
    s = MiniStore()
    sync = connect(ws, clock).sync(None, s.incarnation)
    while len(s.items) < 60:
        s.apply(next(sync))
    done, before = len(s.items), len(ws.calls)
    assert done < 153
    s.run(connect(ws, clock).sync(s.cursor, s.incarnation))
    assert set(s.items) == set(whole.items)
    pages = [v for name, v in ws.calls[before:] if name == "Issues"]
    assert pages[0]["after"]
    assert json.loads(s.cursor)["jobs"] == []


def test_a_resumed_sync_first_applies_removals_made_since_the_crash(ws, clock):
    for n in range(10, 160):
        ws.issue(f"i{n}", "sec")
    s = MiniStore()
    sync = connect(ws, clock).sync(None, s.incarnation)
    while iid("i159") not in s.items:
        s.apply(next(sync))
    ws.team("sec", "private", ["cat"])
    clock.later(600)
    s.apply(next(iter(connect(ws, clock).sync(s.cursor, s.incarnation))))
    assert iid("i159") not in s.visible(user("bob"))


def test_an_expired_page_cursor_restarts_that_list(ws, clock):
    for n in range(10, 160):
        ws.issue(f"i{n}", "eng")
    s = MiniStore()
    sync = connect(ws, clock).sync(None, s.incarnation)
    while len(s.items) < 60:
        s.apply(next(sync))
    real = ws._page

    def expired(kind, values, args, inner):
        if kind == "Issue" and args.get("after") and not expired.done:
            from fake_linear import Refused
            expired.done = True
            raise Refused("bad cursor")
        return real(kind, values, args, inner)

    expired.done = False
    ws._page = expired
    s.run(connect(ws, clock).sync(s.cursor, s.incarnation))
    assert len([i for i in s.items.values() if i.kind == "issue"]) == 152


def test_a_page_that_always_fails_is_reported_after_one_restart(ws, clock):
    for n in range(10, 160):
        ws.issue(f"i{n}", "eng")
    real = ws._page

    def broken(kind, values, args, inner):
        if kind == "Issue" and args.get("after"):
            from fake_linear import Refused
            raise Refused("always")
        return real(kind, values, args, inner)

    ws._page = broken
    s = MiniStore()
    with pytest.raises(Unfinished):
        s.run(connect(ws, clock).sync(None, s.incarnation))
    assert [v["after"] is None for name, v in ws.calls if name == "Issues"] == [True, False, True, False]
    ws._page = real
    s.run(connect(ws, clock).sync(s.cursor, s.incarnation))
    assert iid("i10") in s.items and iid("i159") in s.items


def test_rate_limits_are_waited_out(ws, linear, clock):
    limited = {"errors": [{"message": "slow down", "extensions": {"code": "RATELIMITED"}}]}
    ws.replies = [httpx.Response(429, headers={"Retry-After": "40"}, json=limited), None,
                  httpx.Response(400, json=limited, headers={"X-RateLimit-Requests-Remaining": "0",
                                 "X-RateLimit-Requests-Reset": str(int((clock.now + 90) * 1000))})]
    start = clock.now
    s = full(linear)
    assert iid("i1") in s.items and 90 <= clock.now - start < 130


def test_a_refused_key_raises_and_deletes_nothing(ws, linear, clock):
    s = full(linear)
    ws.replies = [httpx.Response(401, json={"errors": [{"message": "no"}]})]
    clock.later(30)
    with pytest.raises(HttpError) as e:
        s.run(linear.sync(s.cursor, s.incarnation))
    assert e.value.status == 401 and iid("i1") in s.items


def test_partial_data_with_errors_is_a_failure_and_its_text_is_not_repeated(ws, linear):
    ws.broken.add("Issues")
    with pytest.raises(Unfinished) as e:
        full(linear)
    assert "SECRET" not in str(e.value) and "issues i1" in str(e.value)


def test_a_trashed_issue_disappears_with_its_comments(ws, linear, clock):
    s = full(linear)
    clock.later(5)
    ws.comment("c1", "edited, so the comment list has it too", issue="i1")
    ws.issue("i1", "eng", trashed=True, archivedAt="2026-01-01T00:00:00.000Z")
    resync(linear, s, clock)
    assert iid("i1") not in s.items and cid("c1") not in s.items


def test_an_archived_issue_stays(ws, linear):
    ws.issue("i5", "eng", archivedAt="2026-01-01T00:00:00.000Z")
    s = full(linear)
    assert item(s, iid("i5")).properties["archived"] is True


def test_the_sweep_removes_a_deleted_issue_and_all_its_comments(ws, linear, clock):
    ws.document("d1", team="eng")
    ws.project("p1", ["eng"])
    ws.update("u1", "p1", "fine")
    s = full(linear)
    del ws.issues["i1"], ws.comments["c1"]
    kept = set(s.items) - {iid("i1"), cid("c1")}
    clock.later(5)
    s.run(linear.access())
    assert set(s.items) == kept


def test_the_sweep_removes_a_single_deleted_comment(ws, linear, clock):
    ws.comment("c8", "keep", issue="i1")
    s = full(linear)
    del ws.comments["c1"]
    clock.later(5)
    s.run(linear.access())
    assert cid("c1") not in s.items and cid("c8") in s.items


def test_an_interrupted_sweep_deletes_nothing(ws, linear, clock):
    s = full(linear)
    before = set(s.items)
    ws.broken.add("ListComments")
    with pytest.raises(Unfinished):
        s.run(linear.access())
    assert set(s.items) == before


# Records

def test_links_come_only_from_recorded_fields(ws, linear):
    ws.project("p1", ["eng"], lead="bob")
    ws.issue("i5", "eng", assignee="ann", parent="i1", project="p1", creator="cat",
             description="see https://linear.app/acme/issue/ENG-1 and @bob owns this",
             relations=[{"type": "blocks", "relatedIssue": "i1"}, {"type": "duplicate", "relatedIssue": "i1"},
                        {"type": "related", "relatedIssue": "i1"}])
    s = full(linear)
    links = {(x.rel, x.dst) for x in s.links if x.src == iid("i5")}
    assert links == {("assigned_to", user("ann")), ("part_of", iid("i1")), ("blocks", iid("i1")),
                     ("part_of", "linear:project_item:p1"), ("duplicates", iid("i1"))}
    assert all(x.basis == "recorded" and x.origin == "source" for x in s.links)
    assert ("linear:project_item:p1", "led_by", user("bob")) in {(x.src, x.rel, x.dst) for x in s.links}


def test_item_fields(ws, linear):
    ws.project("p1", ["eng"])
    ws.issue("i5", "eng", assignee="ann", creator="cat", dueDate="2026-07-01", project="p1",
             labels=[{"id": "l1", "name": "bug"}],
             attachments=[{"id": "a", "url": "https://github.com/acme/api/pull/12"},
                          {"id": "b", "url": "https://uploads.linear.app/x/y"}])
    i = item(full(linear), iid("i5"))
    assert (i.kind, i.status, i.author_id, i.thread_id) == ("issue", "Todo", user("cat"), i.id)
    assert i.properties == {"key": "ENG-5", "assignee": user("ann"), "due_date": "2026-07-01",
                            "priority": "High", "labels": ["bug"], "project": "Project p1",
                            "linked_urls": ["https://github.com/acme/api/pull/12"]}


def test_status_and_assignee_history(ws, linear):
    def entry(id, **f):
        return {"id": id, "createdAt": f"2026-05-0{id[1]}T00:00:00.000Z", "actorId": "bob"} | f

    ws.issue("i5", "eng", history=[
        entry("h1", fromStateId="s1", toStateId="s2", fromState={"name": "Todo"}, toState={"name": "Done"}),
        entry("h2", toAssigneeId="ann"), entry("h3", fromAssigneeId="ann", toAssigneeId="bob", actorId=None),
        entry("h4", fromStateId="gone", toStateId="s2", toState={"name": "Done"}), entry("h5")])
    s = full(linear)
    got = sorted((c.at.day, c.field, c.old, c.new, c.actor_id) for c in s.changes)
    assert got == [(1, "status", "Todo", "Done", user("bob")),
                   (2, "assignee", None, user("ann"), user("bob")),
                   (3, "assignee", user("ann"), user("bob"), None),
                   (4, "status", "unknown status", "Done", user("bob"))]


def test_long_nested_lists_are_read_to_the_end(ws, linear):
    for n in range(100, 145):
        ws.comment(f"c{n}", "x", issue="i1")
    ws.issue("i1", "eng", labels=[{"id": f"l{n}", "name": f"label {n}"} for n in range(25)],
             history=[{"id": f"h{n}", "createdAt": f"2026-05-01T00:{n:02}:00.000Z", "toAssigneeId": "ann"}
                      for n in range(45)])
    s = full(linear)
    assert len([i for i in s.items.values() if i.thread_id == iid("i1")]) == 47
    assert len(item(s, iid("i1")).properties["labels"]) == 25 and len(s.changes) == 45


def test_inline_comments_on_a_description_or_overview_are_kept_edited_and_moved(ws, linear, clock):
    ws.project("p1", ["eng"])
    ws.comment("c7", "inline", documentContent={"issue": "i1"})
    ws.comment("c8", "inline", documentContent={"project": "p1"})
    s = full(linear)
    assert item(s, cid("c7")).thread_id == iid("i1")
    assert item(s, cid("c8")).thread_id == "linear:project_item:p1"
    clock.later(600)
    s.run(linear.access())
    assert {cid("c7"), cid("c8")} <= s.visible(user("cat"))
    ws.comment("c7", "edited", documentContent={"issue": "i1"})
    ws.comment("c8", "edited", documentContent={"project": "p1"})
    resync(linear, s, clock)
    assert {item(s, cid("c7")).body, item(s, cid("c8")).body} == {"edited"}
    clock.later(600)
    ws.issue("i1", "sec")
    resync(linear, s, clock)
    assert cid("c7") not in s.visible(user("cat")) and cid("c7") in s.visible(user("bob"))


def test_applying_everything_twice_changes_nothing(mixed, linear):
    batches = applied(linear, once := MiniStore())
    twice = MiniStore().run(batches).run(batches)
    assert (once.items, once.links, once.changes) == (twice.items, twice.links, twice.changes)


def test_how_the_token_is_sent(ws, clock):
    list(connect(ws, clock).access(sweep=False))
    list(connect(ws, clock, lambda: "oauth").access(sweep=False))
    assert set(ws.auth) == {"lin_api_x", "Bearer oauth"}


def test_every_query_stays_under_the_complexity_limit(mixed, linear, clock):
    s = full(linear)
    mixed.issue("i1", "eng", labels=[{"id": f"l{n}", "name": "x"} for n in range(30)])
    resync(linear, s, clock)
    list(linear.access())
    assert max(mixed.costs.values()) <= 9_500, mixed.costs


# One failure never stops the rest

CONTENT = ("Issues", "Projects", "Updates", "Documents", "Comments", "ProjectTeams", "SharedIssues",
           "ListUpdates", "ListDocuments")


@pytest.fixture
def busy(ws, clock) -> Workspace:
    """Something of every kind."""
    ws.project("p1", ["eng"])
    ws.update("u1", "p1", "going well")
    ws.document("d1", team="eng")
    ws.comment("c3", "on the update", projectUpdate="u1")
    ws.comment("c4", "on the project", project="p1")
    clock.later(60)
    return ws


def failing_sync(linear, store) -> Unfinished:
    with pytest.raises(Unfinished) as e:
        store.run(linear.sync(store.cursor, store.incarnation))
    return e.value


@pytest.mark.parametrize("query", [q for q in CONTENT if q != "Comments"])    # those come with their parents
def test_a_list_that_fails_from_the_start_leaves_the_others_and_catches_up(busy, linear, clock, query):
    whole = full(linear)
    busy.broken.add(query)
    s = MiniStore()
    for _ in range(3):
        if query == "SharedIssues":
            s.run(linear.sync(s.cursor, s.incarnation))
            with pytest.raises(Unfinished, match="shared issues"):
                s.run(linear.access(sweep=False))
        else:
            failing_sync(linear, s)
        clock.later(60)
    kinds = {i.split(":")[1] for i in s.items}
    lost = {"Issues": {"issue"}, "Projects": {"project_item"}, "Updates": {"project_update"},
            "Documents": {"document"}, "ProjectTeams": {"project_item", "project_update"}}.get(query, set())
    assert {"issue", "project_item", "project_update", "document"} - kinds == lost
    busy.broken.clear()
    resync(linear, s, clock)
    assert s.items == whole.items


@pytest.mark.parametrize("query", CONTENT)
def test_a_list_that_fails_later_loses_nothing_and_misses_nothing(busy, linear, clock, query):
    s = full(linear)
    before = set(s.items)
    busy.broken.add(query)
    for n in range(3):
        clock.later(60)
        busy.issue("i1", "eng", title=f"Edit {n}")
        busy.project("p1", ["eng"], description=f"Edit {n}")
        busy.document("d1", team="eng", content=f"Edit {n}")
        busy.update("u1", "p1", f"Edit {n}")
        busy.comment("c1", f"Edit {n}", issue="i1")
        clock.later(1)
        if query == "SharedIssues":
            s.run(linear.sync(s.cursor, s.incarnation))
        else:
            failing_sync(linear, s)
        assert before <= set(s.items)
        assert query == "Issues" or s.items[iid("i1")].title == f"Edit {n}"
    assert len(json.loads(s.cursor).get("failed", [])) <= 2         # it does not grow
    busy.broken.clear()
    clock.later(60 * 24)
    s.run(linear.sync(s.cursor, s.incarnation))
    assert s.items[iid("i1")].title == s.items["linear:project_item:p1"].body == "Edit 2"
    assert {s.items[i].body for i in (DOC, "linear:project_update:u1", cid("c1"))} == {"Edit 2"}
    assert not json.loads(s.cursor).get("failed")


def spoil(ws, bad: set[str]) -> None:
    """Asking for any of these records in full fails the whole page."""
    real = ws._select

    def select(type_, row, fields):
        if row.get("id") in bad and any(f[0] == "createdAt" for f in fields):
            from fake_linear import Refused
            raise Refused("x")
        return real(type_, row, fields)

    ws._select = select


def test_one_issue_that_fails_does_not_hold_up_its_page_and_is_tried_again(ws, linear, clock):
    for n in range(10, 160):
        ws.issue(f"i{n}", "eng")
    bad = {"i77"}
    spoil(ws, bad)
    s = MiniStore()
    for _ in range(3):
        assert failing_sync(linear, s).args == ("could not read issues i77",)
        assert len([i for i in s.items.values() if i.kind == "issue"]) == 151
        clock.later(60)
    bad.clear()
    resync(linear, s, clock)
    assert iid("i77") in s.items and not json.loads(s.cursor).get("failed")


def test_an_issue_whose_comments_cannot_be_read_does_not_hold_up_the_others(ws, linear, clock):
    for n in range(20, 40):
        ws.comment(f"c{n}", f"comment {n}", issue="i1")
    ws.broken.add("IssueComments:i1")
    s = MiniStore()
    assert failing_sync(linear, s).args == ("could not read issues i1",)
    assert iid("i2") in s.items and iid("i1") not in s.items
    ws.broken.clear()
    resync(linear, s, clock)
    assert {iid("i1"), cid("c39")} <= set(s.items)


def test_when_linear_is_down_the_run_ends_at_once(ws, linear, clock):
    s = full(linear)
    before = set(s.items)
    clock.later(60)
    sync = linear.sync(s.cursor, s.incarnation)
    s.apply(next(sync))
    ws.replies = [httpx.Response(502)] * 1000
    ws.calls.clear()
    with pytest.raises(HttpError):
        s.run(sync)
    assert len(ws.calls) < 20 and set(s.items) == before


@pytest.mark.parametrize("query, kept", [
    ("ListDocuments", {DOC}), ("ListIssues", {iid("i3")}), ("ListUpdates", {"linear:project_update:u1"}),
    ("ListComments", {cid("c1"), cid("c3")})])
def test_a_sweep_still_covers_the_kinds_it_can_list(busy, linear, clock, query, kept):
    busy.issue("i3", "eng")
    busy.document("d2", team="eng")
    busy.update("u2", "p1", "still there")
    busy.comment("c5", "on a kept document", documentContent={"document": "d2"})
    busy.comment("c6", "on a kept update", projectUpdate="u2")
    clock.later(60)
    s = full(linear)
    before = set(s.items)
    assert {cid("c2"), cid("c5"), cid("c6")} <= before
    clock.later(60)
    for table, id in (("documents", "d1"), ("issues", "i3"), ("comments", "c1"), ("updates", "u1")):
        del getattr(busy, table)[id]
    del busy.comments["c3"]
    busy.broken.add(query)
    with pytest.raises(Unfinished, match="the list of"):
        s.run(linear.access())
    gone = {DOC, iid("i3"), cid("c1"), cid("c3"), "linear:project_update:u1"}
    assert set(s.items) == before - gone | kept


# What the store needs to apply exclusions, and hidden text

def test_projects_and_shared_issues_name_the_teams_they_come_from(ws, linear, clock):
    ws.team("legal", "private", ["bob"])
    ws.project("p1", ["legal"])
    ws.project("p2", ["legal", "eng", "ops"])
    ws.team("ops", "private", ["ann"])
    ws.hidden.add("ops")
    ws.issue("i3", "legal")
    ws.share("i3", "cat")
    s = full(linear)
    legal, eng = TEAM.format("legal"), TEAM.format("eng")
    for store in s, s.run(linear.access(sweep=False)):
        assert store.containers[OWN.format("i3")].parents == {legal}
        assert store.containers[PROJECT.format("p1")].parents == {legal}
        assert store.containers[PROJECT.format("p2")].parents == {legal, eng}
        assert store.containers[legal].parents == frozenset()


def test_excluding_a_team_excludes_its_projects_and_shared_issues(ws, linear, clock, tmp_path):
    ws.team("legal", "private", ["bob"])
    ws.project("p1", ["legal"], description="settlement plan")
    ws.issue("i3", "legal", description="lawsuit")
    rules = AdminRules(excluded_containers=frozenset({TEAM.format("legal")}))
    with closing(SqliteStore(tmp_path / "s.db", admin=rules,
                             clock=lambda: datetime.fromtimestamp(clock.now, UTC))) as store:
        for shared in False, True:
            if shared:
                ws.share("i3", "cat")
            for batch in linear.sync(store.cursor("linear"), store.incarnation):
                store.apply(batch)
            for name in "bob", "cat":
                scope = store.resolve_scope(Caller(f"person:{user(name)}", Grant(private=True)))
                assert iid("i1") in store.items(scope, [iid("i1")])
                assert not store.items(scope, [iid("i3"), "linear:project_item:p1"])
            clock.later(5)


def test_comments_in_markdown_are_not_stored(ws, linear):
    hidden = "<!-- HIDDEN ENG-1 -->"
    ws.issue("i3", "eng", title=f"T {hidden}", description=f"Body {hidden} `<!-- shown -->`")
    ws.comment("c3", f"Said {hidden}", issue="i3")
    ws.document("d1", team="eng", content=f"Doc\n{hidden}")
    text = full(linear).visible_text(user("ann"))
    assert "HIDDEN" not in text and "`<!-- shown -->`" in text and "Said" in text


# A list that fails holds up no deletion elsewhere, and deletes nothing itself

@pytest.fixture
def mixed_up(busy, clock) -> Workspace:
    """Deletable things in a team, a project and a shared issue, and a second project."""
    busy.project("p2", ["eng"])
    for n in ("i3", "i4"):
        busy.issue(n, "eng")
    busy.share("i4", "cat")
    busy.comment("c5", "on the shared one", issue="i4")
    busy.comment("c6", "on the kept one", issue="i2")
    busy.document("d2", team="eng")
    busy.document("d3", project="p1")
    busy.document("d4", isWorkspaceLevel=True)
    clock.later(60)
    return busy


GONE = {iid("i3"), cid("c5"), cid("c6"), "linear:document:d2", "linear:document:d4"}


@pytest.mark.parametrize("query", ["ProjectTeams", "SharedIssues", "Users"])
def test_a_failing_list_does_not_stop_the_sweep_of_the_rest(mixed_up, linear, clock, query):
    s = full(linear)
    clock.later(60)
    before = set(s.items)
    assert GONE <= before
    for table, id in (("issues", "i3"), ("comments", "c5"), ("comments", "c6"), ("documents", "d2"),
                      ("documents", "d4")):
        del getattr(mixed_up, table)[id]
    mixed_up.broken.add(query)
    with pytest.raises(Unfinished):
        s.run(linear.access())
    unknown = {cid("c5")} if query == "SharedIssues" else set()     # hidden meanwhile
    assert set(s.items) == before - GONE | unknown


def test_a_team_list_that_fails_halfway_does_not_stop_the_sweep_of_the_teams_it_read(ws, clock):
    ws.page_limit = 1
    linear = connect(ws, clock)
    s = full(linear)
    clock.later(60)
    del ws.issues["i1"], ws.issues["i2"], ws.comments["c1"], ws.comments["c2"]
    real = ws._page

    def fail_late(kind, values, args, inner):
        if kind == "Team" and args.get("after"):
            from fake_linear import Refused
            raise Refused("x")
        return real(kind, values, args, inner)

    ws._page = fail_late
    with pytest.raises(Unfinished, match="teams"):
        s.run(linear.access())
    assert len({iid("i1"), iid("i2")} & set(s.items)) == 1      # that of the team it did not reach


def test_one_project_whose_teams_cannot_be_read_does_not_hide_the_others(ws, linear, clock):
    teams = [f"t{n:02}" for n in range(25)]
    for t in teams:
        ws.team(t, "private", ["bob"])
    ws.project("p1", teams)
    ws.project("p2", ["sec"])
    s = full(linear)
    ws.broken.add("ProjectTeamsRest:p1")
    clock.later(60)
    with pytest.raises(Unfinished, match="teams of project p1"):
        s.run(linear.access())
    assert not s.containers[PROJECT.format("p1")].acl.complete
    assert {"linear:project_item:p1", "linear:project_item:p2"} <= set(s.items)
    assert "linear:project_item:p2" in s.visible(user("bob"))


@pytest.mark.parametrize("query", ["ProjectTeams", "SharedIssues"])
def test_a_failing_list_does_not_keep_a_team_that_is_gone(mixed_up, linear, clock, query):
    s = full(linear)
    mixed_up.hidden.add("sec")
    mixed_up.broken.add(query)
    clock.later(5)
    with pytest.raises(Unfinished):
        s.run(linear.access(sweep=False))
    assert TEAM.format("sec") not in s.containers
    assert {PROJECT.format("p1"), OWN.format("i4")} <= set(s.containers)


def test_what_is_archived_or_trashed_goes_even_while_projects_cannot_be_read(mixed_up, linear, clock):
    s = full(linear)
    clock.later(60)
    mixed_up.broken.add("ProjectTeams")
    mixed_up.updates["u1"] |= {"archivedAt": "2026-06-01T00:00:00.000Z"}
    mixed_up.document("d3", project="p1", trashed=True)
    failing_sync(linear, s)
    mixed_up.broken.clear()
    resync(linear, s, clock)
    assert not {"linear:project_update:u1", "linear:document:d3"} & set(s.items)


def test_a_deactivated_person_loses_shares_and_teams_while_the_user_list_fails(ws, linear, clock):
    ws.share("i2", "cat")
    ws.team("sec", "private", ["bob", "ann"])
    s = full(linear)
    ws.users["cat"]["active"] = ws.users["ann"]["active"] = False
    ws.broken.add("Users")
    clock.later(5)
    with pytest.raises(Unfinished, match="people"):
        s.run(linear.access(sweep=False))
    own = s.containers[OWN.format("i2")]
    assert own.acl.complete and user("cat") not in own.acl.principals
    assert s.members["linear:team:sec:members"] == [user("bob")]
    assert iid("i2") in s.visible(user("bob")) and iid("i2") not in s.visible(user("cat"))


def test_text_cut_on_doubt_says_so(ws, linear):
    ws.issue("i3", "eng", description='`<!--` and [x](u "<!--")\n\nrest')
    s = full(linear)
    assert s.items[iid("i3")].properties["truncated"] is True
    assert "truncated" not in s.items[iid("i1")].properties


def test_a_limited_list_of_people_does_not_hold_up_the_projects_check(mixed, linear, clock):
    store = MiniStore().run(linear.sync(None, lambda container: None))
    assert "linear:project:p1" in store.containers
    del mixed.projects["p1"]
    clock.later(30)

    def server(request):
        if json.loads(request.content)["query"].startswith("query Users("):
            return httpx.Response(429, headers={"Retry-After": "30"})
        return mixed(request)
    client = httpx.Client(transport=httpx.MockTransport(server))
    limited = LinearConnector("lin_api_x", client, now=clock.time, sleep=clock.sleep)
    with pytest.raises(Unfinished, match="people"):
        store.run(limited.access(sweep=False))
    assert "linear:project:p1" not in store.containers


def test_a_limit_in_the_middle_of_an_import_does_not_start_the_list_again(ws, clock):
    for n in range(10, 260):
        ws.issue(f"i{n}", "eng")
    refuse = [False]

    def server(request):
        body = json.loads(request.content)
        if refuse[0] and body["query"].startswith("query Issues("):      # Linear sends limits as 400
            return httpx.Response(400, json={"errors": [{"extensions": {"code": "RATELIMITED"}}]})
        return ws(request)
    client = httpx.Client(transport=httpx.MockTransport(server))
    linear = LinearConnector("lin_api_x", client, now=clock.time, sleep=clock.sleep)
    store, batches = MiniStore(), linear.sync(None, lambda container: None)
    while not any(i.startswith("linear:issue:") for i in store.items):
        store.apply(next(batches))
    saved = json.loads(store.cursor)["jobs"][0]["after"]
    assert saved
    refuse[0] = True
    with pytest.raises(Unfinished, match=r"issues \(rate limited\)"):
        for batch in batches:
            store.apply(batch)
    # The list waits at its page, and the lists behind it were read.
    assert [job["after"] for job in json.loads(store.cursor)["failed"]] == [saved]
    assert {"Updates", "Documents"} <= {name for name, _ in ws.calls}
    refuse[0] = False
    ws.calls.clear()
    store.run(linear.sync(store.cursor, store.incarnation))
    assert [v["after"] for name, v in ws.calls if name == "Issues"][0] == saved
    assert len([i for i in store.items if i.startswith("linear:issue:")]) >= 250


def test_a_limit_that_outlasts_the_tries_on_a_list_of_changes_reads_it_in_parts(ws, clock):
    for n in range(10, 40):
        ws.issue(f"i{n}", "eng")
    store = MiniStore().run(connect(ws, clock).sync(None, lambda container: None))
    clock.later(30)
    for n in range(10, 40):
        ws.issue(f"i{n}", "eng", title="new title")
    ws.issue("i10", "sec")
    left = [6]      # one request's tries

    def server(request):
        if left[0] and json.loads(request.content)["query"].startswith("query Issues("):
            left[0] -= 1
            return httpx.Response(400, json={"errors": [{"extensions": {"code": "RATELIMITED"}}]})
        return ws(request)
    client = httpx.Client(transport=httpx.MockTransport(server))
    linear = LinearConnector("lin_api_x", client, now=clock.time, sleep=clock.sleep)
    store.run(linear.sync(store.cursor, store.incarnation))
    assert store.items["linear:issue:i10"].container_id == "linear:team:sec"
    assert sum(i.title.endswith("new title") for i in store.items.values()) == 29
