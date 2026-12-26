from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import httpx
import pytest
from connector_store import MiniStore

from indexer.connectors.http import HttpError
from indexer.connectors.linear import LinearConnector
from indexer.models import Item

sys.path.insert(0, str(Path(__file__).parent / "fixtures" / "linear"))
from fake_linear import Workspace  # noqa: E402

TEAM, PROJECT, OWN = "linear:team:{}", "linear:project:{}", "linear:shared_issue:{}"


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
    s = MiniStore().run(linear.access(sweep=False))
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
    clock.later(5)
    batches = list(linear.access(sweep=False))
    assert all(not b.items and b.cursor is None and not b.scans for b in batches)
    assert s.run(batches).visible(user("bob")) & {iid("i2"), cid("c2")} == set()
    assert all(c.acl.observed_at.timestamp() == clock.now for c in s.containers.values())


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


def test_access_finishes_while_a_sync_waits_for_its_budget(ws, clock):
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
    thread = threading.Thread(target=lambda: done.extend(linear.sync(s.cursor, s.incarnation)), daemon=True)
    thread.start()
    try:
        assert waiting.wait(20)
        ws.team("sec", "private", [])
        s.run(linear.access())
        assert iid("i2") not in s.visible(user("bob")) and not done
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


def test_losing_the_list_of_shared_issues_closes_the_known_ones(ws, linear, clock):
    ws.share("i2", "cat")
    s = full(linear)
    ws.broken.add("SharedIssues")
    clock.later(30)
    batches = applied(linear, s)
    assert all(b.all_containers is None for b in batches)
    assert not s.containers[OWN.format("i2")].acl.complete
    assert iid("i2") not in s.visible(user("cat")) and iid("i1") in s.visible(user("ann"))
    ws.broken.clear()
    resync(linear, s, clock)
    assert iid("i2") in s.visible(user("cat"))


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
    assert "linear:document:d1" in s.items and cid("c5") in s.items
    clock.later(5)
    ws.document("d1", team=None, personalUser="ann")
    resync(linear, s, clock)
    assert "linear:document:d1" not in s.items and cid("c5") not in s.items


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
    with pytest.raises(HttpError) as e:
        full(linear)
    assert "SECRET" not in str(e.value) and "INVALID_INPUT" in str(e.value)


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
    with pytest.raises(HttpError):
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


def test_comments_on_an_issue_description_are_left_out(ws, linear):
    # Their place in Issue.comments is undocumented, so a move of the issue could leave them behind.
    ws.comment("c7", "inline", documentContent={"issue": "i1"})
    assert cid("c7") not in full(linear).items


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
