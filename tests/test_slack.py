import json
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from importlib.resources import files

import pytest
from fixtures.slack.fake import NOW, FakeSlack, FakeSocket, Mirror, person, ts

from indexer.connectors.slack import (
    HIDDEN_CHANNEL,
    SlackError,
    channels_importing,
    message_text,
    plain_text,
    show_channels,
)
from indexer.knowledge import extract_refs
from indexer.models import AdminRules, Caller, Grant
from indexer.store import SqliteStore
from indexer.sync import Scheduler

DAY = timedelta(days=1)


@pytest.fixture
def slack():
    fake = FakeSlack()
    fake.channel("CPUB", "payments", ["UBOT", "UASHA", "UGUS"])
    fake.channel("CPRIV", "leads", ["UBOT", "UASHA"], private=True)
    return fake


def synced(slack, **options):
    connector, mirror = slack.connector(**options), Mirror()
    mirror.run(mirror.sync(connector))
    return connector, mirror


def event(body, eid="Ev1", at=None):
    return {"event_id": eid, "event": {"event_ts": at or ts(NOW)} | body}


def names(user):
    return {"U1": "Asha"}.get(user, user)


# Text

@pytest.mark.parametrize("raw, shown", [
    ("Hi <@U1>, ask <@U1|asha>", "Hi @Asha, ask @Asha"),
    ("See <https://x.io/a?b=1&amp;c=2>", "See https://x.io/a?b=1&c=2"),
    ("<https://x.io/a|the doc>", "[the doc](https://x.io/a)"),
    ("<http://x.io|x.io>", "http://x.io"),
    ("<!here> <!subteam^S1|@eng> <!subteam^S1>", "@here @eng @user-group"),
    ("<!date^1^{date}|1 Jan>", "1 Jan"),
    ("<mailto:a@x.io|a@x.io>", "a@x.io"),
    ("a &lt; b &amp;&amp; c", "a < b && c"),
    ("run ```x = 1 &lt; 2\n<http://x.io|x.io>``` ok", "run \n```\nx = 1 < 2\nx.io\n```\n ok"),
    ("<https://acme.slack.com/archives/C1/p17?thread_ts=1.2&amp;cid=C1>",
     "https://acme.slack.com/archives/C1/p17"),
])
def test_markup_becomes_readable(raw, shown):
    assert plain_text(raw, names) == shown


def test_channel_names_are_never_stored_and_are_resolved_per_reader():
    text = plain_text("moved to <#CSECRET|project-falcon> from <#CPUB|payments>", names)
    assert "falcon" not in text and "payments" not in text
    shown = show_channels(text, {"slack:channel:CPUB": "#payments"})
    assert shown == f"moved to {HIDDEN_CHANNEL} from #payments"
    assert show_channels("<#CNONE>", {}) == show_channels("<#CSECRET>", {})


def test_previews_and_quoted_messages_are_left_out():
    text = message_text({"text": "look", "attachments": [
        {"is_msg_unfurl": True, "channel_id": "CPRIV", "channel_name": "leads", "text": "secret"},
        {"from_url": "https://docs.example.com/1", "title": "private plan"},
        {"title": "Alert", "text": "disk full", "fields": [{"title": "host", "value": "db1"}]},
    ]}, names)
    assert text == "look\nAlert\ndisk full\nhost: db1"


def test_blocks_are_used_when_there_is_no_text():
    rich = {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
        {"type": "text", "text": "ask <b> "}, {"type": "user", "user_id": "U1"},
        {"type": "text", "text": " in "}, {"type": "channel", "channel_id": "C9"}]}]}
    assert message_text({"text": "", "blocks": [rich]}, names) == "ask <b> @Asha in <#C9>"


# Records

def test_items_carry_thread_author_time_and_canonical_url(slack):
    root = slack.post("CPUB", "Should we <https://github.com/a/b/pull/123|merge>?", ago=2 * DAY)
    slack.post("CPUB", "Yes", user="UBEN", thread=root, ago=DAY, edited={"user": "UBEN", "ts": ts(NOW)})
    _, mirror = synced(slack)
    first, reply = mirror.items[f"slack:msg:CPUB/{root}"], next(
        i for i in mirror.items.values() if i.body == "Yes")
    assert first.thread_id == first.id == reply.thread_id
    assert first.title == "Asha: Should we merge?" and reply.title == "Ben"
    assert first.url == f"https://acme.slack.com/archives/CPUB/p{root.replace('.', '')}"
    assert reply.author_id == "slack:user:UBEN"
    assert reply.updated_at > reply.created_at
    assert first.created_at.microsecond == 100


def test_a_link_to_a_reply_opens_it_in_its_thread(slack):
    root = slack.post("CPUB", "Ship on Friday?", ago=2 * DAY)
    reply = slack.post("CPUB", "Yes", thread=root, ago=DAY)
    shared = slack.post("CPUB", "Also seen here", thread=root, ago=DAY, subtype="thread_broadcast")
    _, mirror = synced(slack)

    def url(stamp):
        return mirror.items[f"slack:msg:CPUB/{stamp}"].url

    def plain(stamp):
        return f"https://acme.slack.com/archives/CPUB/p{stamp.replace('.', '')}"
    assert url(root) == plain(root)
    assert url(reply) == f"{plain(reply)}?thread_ts={root}&cid=CPUB"
    assert url(shared) == f"{plain(shared)}?thread_ts={root}&cid=CPUB"


def test_a_pasted_link_to_a_reply_still_finds_it_in_the_real_store(slack, tmp_path):
    root = slack.post("CPUB", "Ship on Friday?", ago=2 * DAY)
    reply = slack.post("CPUB", "Yes", thread=root, ago=DAY)
    path = f"https://acme.slack.com/archives/CPUB/p{reply.replace('.', '')}"
    pasted = slack.post("CPUB", f"As agreed: <{path}?thread_ts={root}&amp;cid=CPUB>")
    connector = slack.connector()
    with closing(SqliteStore(tmp_path / "s.db", extract_refs=extract_refs, clock=lambda: slack.now)) as store:
        for batch in connector.sync(None, store.incarnation, store.reply_threads):
            store.apply(batch)
        scope = store.resolve_scope(Caller(store.person_of("slack:user:UASHA"), Grant()))
        found = f"slack:msg:CPUB/{reply}"
        assert store.find(scope, [path]) == {path: [found]}
        assert found in {link.dst for link in store.links(scope, f"slack:msg:CPUB/{pasted}")}


def test_join_messages_and_deletion_markers_are_not_items(slack):
    slack.post("CPUB", "<@UBEN> has joined the channel", subtype="channel_join")
    root = slack.post("CPUB", "This message was deleted.", subtype="tombstone")
    slack.post("CPUB", "reply stays", thread=root, ago=timedelta(minutes=5))
    assert synced(slack)[1].bodies() == ["reply stays"]


# Access

def test_public_channel_is_for_full_members_and_guests_inside_it(slack):
    _, mirror = synced(slack)
    assert mirror.containers["slack:channel:CPUB"].acl.mode == "members"
    assert mirror.readers("CPUB") == {"UASHA", "UBEN", "UGUS"}
    slack.members["CPUB"].remove("UGUS")
    mirror.run(slack.connector().access())
    assert mirror.readers("CPUB") == {"UASHA", "UBEN"}


def test_private_channel_has_exactly_its_members(slack):
    slack.page = 1      # the member list spans pages
    assert synced(slack)[1].readers("CPRIV") == {"UASHA"}


def test_outsiders_and_unclear_accounts_are_not_members_and_lose_their_email(slack):
    unclear = person("UNEW", "New")
    del unclear["is_restricted"]
    slack.users["UNEW"] = unclear
    slack.channels["CPUB"]["is_ext_shared"] = True
    slack.members["CPUB"].append("UEXT")
    _, mirror = synced(slack)
    eve = mirror.people["slack:user:UEXT"]
    assert not eve.is_member and eve.email is None and not eve.email_verified
    assert not mirror.people["slack:user:UNEW"].is_member
    assert mirror.readers("CPUB") == {"UASHA", "UBEN", "UGUS", "UEXT"}
    assert mirror.people["slack:user:UASHA"].email_verified


def test_unreadable_member_list_hides_a_private_channel(slack):
    slack.fail["conversations.members", "CPRIV"] = "missing_scope"
    slack.fail["conversations.members", "CPUB"] = "missing_scope"
    mirror = Mirror()
    assert "missing_scope" in mirror.try_run(mirror.sync(slack.connector()))
    assert mirror.readers("CPRIV") == set()
    assert not mirror.containers["slack:channel:CPRIV"].acl.complete
    assert mirror.readers("CPUB") == {"UASHA", "UBEN"}      # guests only by a list we could not read


def test_direct_messages_only_when_asked_for(slack):
    slack.channel("DIM", None, ["UBOT", "UASHA"], private=True, is_im=True, user="UASHA")
    assert "slack:channel:DIM" not in synced(slack)[1].containers
    _, mirror = synced(slack, direct_messages=True)
    assert mirror.readers("DIM") == {"UASHA"}
    assert mirror.containers["slack:channel:DIM"].acl.mode == "restricted"


def test_access_repairs_lost_conversion_leave_deactivation_and_removal(slack):
    slack.channel("CGONE", "old", ["UBOT", "UASHA"])
    slack.post("CGONE", "bye")
    connector, mirror = synced(slack)
    slack.channels["CPUB"]["is_private"] = True
    slack.members["CPRIV"].remove("UASHA")
    slack.members["CGONE"].remove("UBOT")
    slack.users["UGUS"]["deleted"] = True
    slack.now += timedelta(minutes=1)
    mirror.run(slack.connector().access(sweep=False))        # a new process, which knows nothing
    assert mirror.readers("CPUB") == {"UASHA"}
    assert mirror.readers("CPRIV") == set()
    assert "slack:channel:CGONE" not in mirror.containers and mirror.bodies() == []


def test_access_lists_removals_first_and_restricted_channels_before_public(slack):
    batches = list(slack.connector().access(sweep=False))
    assert batches[1].all_containers == {"slack:channel:CPUB", "slack:channel:CPRIV"}
    kinds = [c.kind for b in batches for c in b.containers]
    assert kinds == ["private_channel", "public_channel"]
    assert not any(b.items or b.scans for b in batches)


def test_a_broken_listing_never_claims_to_be_complete(slack):
    slack.fail["users.conversations"] = "missing_scope"
    seen = []
    with pytest.raises(SlackError):
        for batch in slack.connector().access():
            seen.append(batch)
    assert all(b.all_containers is None for b in seen)


def test_sweep_finds_deleted_messages_without_sending_content(slack):
    root = slack.post("CPUB", "keep")
    reply = slack.post("CPUB", "reply", thread=root, ago=timedelta(minutes=9))
    slack.post("CPUB", "reply 2", thread=root, ago=timedelta(minutes=8))
    lone = slack.post("CPUB", "lone")
    _, mirror = synced(slack)
    del slack.messages["CPUB"][reply], slack.messages["CPUB"][lone]
    slack.now += timedelta(minutes=1)
    batches = mirror.run(slack.connector().access())
    assert not any(b.items for b in batches)
    assert mirror.bodies() == ["keep", "reply 2"]


# Sync

def test_backfill_is_newest_first_across_channels(slack):
    slack.page = 2
    for cid in ("CPUB", "CPRIV"):
        for days in (1, 30, 80, 100, 300, 500):
            slack.post(cid, f"{cid} {days}", ago=days * DAY)
    batches = list(slack.connector().sync(None, lambda container: 1))
    ages = [[(NOW - i.created_at).days for i in b.items] for b in batches if b.items]
    first_old = next(n for n, page in enumerate(ages) if min(page) >= 90)
    assert not [page for page in ages[first_old:] if min(page) < 90]
    assert sum(map(len, ages)) == 12


def test_containers_come_before_their_items(slack):
    slack.post("CPUB", "a")
    seen = set()
    for batch in slack.connector().sync(None, lambda container: 1):
        seen |= {c.id for c in batch.containers}
        assert {i.container_id for i in batch.items} <= seen


def test_interrupted_backfill_resumes_without_starting_over(slack):
    slack.page = 5
    for n in range(40):
        slack.post("CPUB", f"m{n:02}", ago=timedelta(hours=n + 1))
    mirror = Mirror()
    for batch in mirror.sync(slack.connector()):
        mirror.apply(batch)
        if len(mirror.items) >= 20:
            break
    slack.calls.clear()
    mirror.run(mirror.sync(slack.connector()))
    assert len(mirror.items) == 40
    assert slack.calls["conversations.history"] <= 5


@pytest.mark.parametrize("applied", [False, True])
def test_a_sync_that_dies_after_the_first_history_page_leaves_no_gap(slack, applied):
    slack.page = 4
    posted = {f"m{n:02}" for n in range(12)}
    for n in range(12):
        slack.post("CPUB", f"m{n:02}", ago=timedelta(hours=n + 1))
    mirror = Mirror()
    for batch in mirror.sync(slack.connector()):
        if batch.items:     # the process dies before or after the first page is stored
            if applied:
                mirror.apply(batch)
            break
        mirror.apply(batch)
    assert len(mirror.items) == (4 if applied else 0)
    slack.now += timedelta(minutes=20)
    slack.post("CPUB", "while it was down", ago=timedelta(minutes=1))
    mirror.run(mirror.sync(slack.connector()))
    assert set(mirror.bodies()) == posted | {"while it was down"}


@pytest.mark.parametrize("answered_before", [False, True])
def test_a_new_reply_to_a_thread_a_month_old_arrives_within_a_day(slack, answered_before):
    root = slack.post("CPUB", "root", ago=30 * DAY)
    if answered_before:
        slack.post("CPUB", "early", thread=root, ago=29 * DAY)
    for n in range(6):
        slack.post("CPUB", f"later {n}", ago=(n + 3) * DAY)
    slack.page = 3
    _, mirror = synced(slack)
    slack.now += timedelta(hours=1)
    slack.post("CPUB", "a month later", thread=root, ago=timedelta(minutes=1))
    resync(slack, mirror, after=timedelta(hours=24))
    assert "a month later" in mirror.bodies()


def test_a_reply_event_for_a_thread_a_month_old_is_stored_at_once(slack):
    root = slack.post("CPUB", "root", ago=30 * DAY)
    connector, mirror = synced(slack)
    reply = slack.post("CPUB", "a month later", thread=root, ago=timedelta(0))
    mirror.run(connector.on_event(event({"channel": "CPUB"} | slack.messages["CPUB"][reply], at=reply)))
    item = mirror.items[f"slack:msg:CPUB/{reply}"]
    assert item.thread_id == f"slack:msg:CPUB/{root}"


def long_thread(slack, replies=7):
    root = slack.post("CPUB", "root", ago=30 * DAY)
    for n in range(replies):
        slack.post("CPUB", f"r{n}", thread=root, ago=(29 - n) * DAY)
    return root


def test_every_page_of_thread_replies_is_read_again_after_an_interruption(slack):
    long_thread(slack)
    slack.page = 2
    mirror = Mirror()
    for batch in mirror.sync(slack.connector()):
        if batch.items:
            break
        mirror.apply(batch)
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.bodies() == sorted(["root", *(f"r{n}" for n in range(7))])
    slack.post("CPUB", "new", thread=next(iter(slack.messages["CPUB"])), ago=timedelta(minutes=1))
    resync(slack, mirror)
    assert "new" in mirror.bodies() and len(mirror.items) == 9


def test_a_thread_whose_second_page_fails_loses_nothing_and_is_retried(slack):
    root = long_thread(slack)
    slack.page = 2
    _, mirror = synced(slack)
    before, whole = mirror.bodies(), slack.conversations_replies
    slack.post("CPUB", "new", thread=root, ago=timedelta(minutes=1))
    slack.conversations_replies = lambda p: ({"ok": False, "error": "fatal_error"} if p.get("cursor")
                                             else whole(p))
    slack.now += timedelta(hours=25)
    assert "CPUB" in mirror.try_run(mirror.sync(slack.connector()))
    assert mirror.bodies() == before
    slack.conversations_replies = whole
    slack.now += timedelta(hours=1)
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.bodies() == sorted([*before, "new"])


def test_a_budget_ends_a_long_backfill_and_the_next_call_continues(slack):
    slack.page = 1
    for n in range(150):
        slack.post("CPUB", f"m{n}", ago=timedelta(hours=n + 1))
    mirror, calls = Mirror(), 0
    while len(mirror.items) < 150:
        mirror.run(mirror.sync(slack.connector(budget=timedelta(minutes=1))))
        calls += 1
        assert calls < 20
    assert calls > 1


def test_poll_finds_new_edited_deleted_and_late_replies(slack):
    root = slack.post("CPUB", "root", ago=20 * timedelta(hours=1))
    edited = slack.post("CPUB", "before", ago=timedelta(hours=9))
    gone = slack.post("CPUB", "gone", ago=timedelta(hours=8))
    _, mirror = synced(slack)
    slack.now += timedelta(minutes=30)
    slack.messages["CPUB"][edited] |= {"text": "after", "edited": {"ts": ts(slack.now)}}
    del slack.messages["CPUB"][gone]
    slack.post("CPUB", "new", ago=timedelta(minutes=1))
    slack.post("CPUB", "late reply", thread=root, ago=timedelta(minutes=1))
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.bodies() == ["after", "late reply", "new", "root"]


def test_interrupted_poll_leaves_no_gap(slack):
    _, mirror = synced(slack)
    slack.now += 5 * DAY
    slack.page = 3
    for n in range(12):
        slack.post("CPUB", f"n{n:02}", ago=timedelta(hours=n + 1))
    for batch in mirror.sync(slack.connector()):
        mirror.apply(batch)
        if batch.items:
            break
    mirror.run(mirror.sync(slack.connector()))
    assert len(mirror.items) == 12


def test_rereading_finds_old_deletions_and_edited_replies(slack):
    root = slack.post("CPUB", "root", ago=200 * DAY)
    reply = slack.post("CPUB", "draft", thread=root, ago=199 * DAY)
    gone = slack.post("CPUB", "gone", ago=150 * DAY)
    _, mirror = synced(slack)
    del slack.messages["CPUB"][gone]
    slack.messages["CPUB"][reply]["text"] = "final"
    slack.now += timedelta(hours=1)
    mirror.run(mirror.sync(slack.connector()))
    assert "gone" in mirror.bodies()        # not due yet
    slack.now += DAY
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.bodies() == ["final", "root"]


def test_channel_that_left_and_returned_is_read_again(slack):
    slack.post("CPRIV", "deal", ago=10 * DAY)
    connector, mirror = synced(slack)
    slack.members["CPRIV"].remove("UBOT")
    slack.now += timedelta(minutes=20)
    mirror.run(mirror.sync(connector))
    assert mirror.bodies() == [] and "CPRIV" not in json.loads(mirror.cursor)["channels"]
    slack.members["CPRIV"].append("UBOT")
    slack.now += timedelta(minutes=20)
    mirror.run(mirror.sync(connector))
    assert mirror.bodies() == ["deal"]


def test_return_between_two_syncs_in_other_processes_is_read_again(slack):
    slack.post("CPRIV", "deal", ago=10 * DAY)
    _, mirror = synced(slack)
    slack.members["CPRIV"].remove("UBOT")
    slack.now += timedelta(minutes=1)
    mirror.run(slack.connector().access(sweep=False))
    slack.members["CPRIV"].append("UBOT")
    slack.now += timedelta(minutes=1)
    mirror.run(slack.connector().access(sweep=False))
    assert mirror.bodies() == []
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.bodies() == ["deal"]


def test_access_is_not_held_up_by_a_sync_that_waits_for_a_rate_limit(slack):
    slack.post("CPUB", "hello")
    slack.limit_once = {"conversations.history"}
    waiting, go_on = threading.Event(), threading.Event()

    def sleep(seconds):
        waiting.set()
        assert go_on.wait(20)
        slack.sleep(seconds)

    connector, mirror, done = slack.connector(sleep=sleep), Mirror(), []
    thread = threading.Thread(
        target=lambda: done.extend(mirror.run(mirror.sync(connector))), daemon=True)
    thread.start()
    assert waiting.wait(20)
    slack.members["CPRIV"].remove("UASHA")
    slack.now += timedelta(seconds=1)
    mirror.run(connector.access(sweep=False))       # finishes while sync still waits
    assert not go_on.is_set() and mirror.readers("CPRIV") == set()
    go_on.set()
    thread.join(20)
    assert mirror.bodies() == ["hello"] and done[-1].cursor and mirror.readers("CPRIV") == set()


def test_links_in_messages_become_references(slack):
    slack.post("CPUB", "see <https://github.com/acme/billing/pull/123|the fix>, "
                       "<https://linear.app/acme/issue/ENG-7/slow> and "
                       "<https://other.slack.com/archives/C9/p1712345678000100?thread_ts=1.2&amp;cid=C9>")
    refs = {(r.basis, r.key.lower()) for i in synced(slack)[1].items.values() for r in extract_refs(i)}
    assert {k for basis, k in refs if basis == "stated"} >= {
        "acme/billing#123", "eng-7", "https://other.slack.com/archives/c9/p1712345678000100"}


def test_sync_itself_notices_a_conversion_and_a_rename(slack):
    _, mirror = synced(slack)
    slack.channels["CPUB"] |= {"is_private": True, "name": "payments-core"}
    slack.now += timedelta(minutes=1)
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.readers("CPUB") == {"UASHA", "UGUS"}
    assert mirror.containers["slack:channel:CPUB"].name == "#payments-core"


def test_archived_channels_stay_readable(slack):
    slack.post("CPUB", "still here")
    slack.channels["CPUB"]["is_archived"] = True
    _, mirror = synced(slack)
    assert mirror.bodies() == ["still here"] and "UBEN" in mirror.readers("CPUB")


def test_rate_limits_are_respected(slack):
    slack.page = 1
    slack.limit_once = {"conversations.history"}
    for n in range(60):
        slack.post("CPUB", f"m{n}", ago=timedelta(hours=n + 1))
    _, mirror = synced(slack, budget=timedelta(hours=1))
    assert len(mirror.items) == 60
    assert slack.waited >= 60       # 50 a minute, plus Slack's own 30 seconds


def test_a_limit_that_outlasts_the_tries_is_called_one_and_the_others_are_still_read(slack):
    slack.post("CPUB", "a")
    slack.post("CPRIV", "b")
    slack.limit_always = {("conversations.history", "CPRIV")}
    mirror = Mirror()
    failure = mirror.try_run(mirror.sync(slack.connector()))
    assert "CPRIV (rate limited)" in failure and "network" not in failure
    assert mirror.bodies() == ["a"]
    assert slack.calls["conversations.history"] == 5 + 1        # one request's tries, and the other channel
    assert slack.calls["auth.test"] == 1                        # nothing asks whether Slack is down


def test_one_limited_member_list_does_not_hold_up_the_next_channels(slack):
    slack.channel("CTWO", "two", ["UBOT", "UASHA"], private=True)
    connector, mirror = synced(slack)
    slack.members["CTWO"].remove("UASHA")
    slack.limit_always = {("conversations.members", "CPRIV")}
    slack.now += timedelta(minutes=16)
    failure = mirror.try_run(connector.access(sweep=False))
    assert "the members of CPRIV (rate limited)" in failure
    assert mirror.readers("CTWO") == set() and mirror.readers("CPRIV") == set()


def test_a_long_wait_ends_the_run_but_the_next_one_still_reads_the_accounts(slack, tmp_path):
    slack.post("CPUB", "public text")
    connector = slack.connector()
    with closing(SqliteStore(tmp_path / "s.db", clock=lambda: slack.now)) as store:
        scheduler = Scheduler(tmp_path / "s.db", store, {"slack": lambda: connector},
                              clock=lambda: slack.now, jitter=lambda: 0)
        scheduler.run_due(("access", "content"))
        person = store.person_of("slack:user:UASHA")
        slack.now += timedelta(minutes=16)
        slack.retry_after, slack.limit_always = 14400, {"conversations.members"}
        scheduler.run_due(("access",))
        slack.users["UASHA"] |= {"deleted": True, "updated": 9}
        slack.now += timedelta(minutes=15)
        scheduler.run_due(("access",))
        assert "slack:channel:CPUB" not in store.resolve_scope(Caller(person, Grant(private=True))).containers


def test_a_long_wait_on_replies_does_not_delay_removing_a_deleted_message(slack, tmp_path):
    gone = slack.post("CPUB", "to be deleted", ago=timedelta(hours=5))
    root = slack.post("CPRIV", "root", ago=timedelta(hours=3))
    slack.post("CPRIV", "reply", thread=root, ago=timedelta(minutes=10))
    connector = slack.connector()
    with closing(SqliteStore(tmp_path / "s.db", clock=lambda: slack.now)) as store:
        scheduler = Scheduler(tmp_path / "s.db", store, {"slack": lambda: connector},
                              clock=lambda: slack.now, jitter=lambda: 0)
        scheduler.run_due(("access", "content"))
        person = store.person_of("slack:user:UASHA")
        slack.retry_after, slack.limit_always = 14400, {"conversations.replies"}
        asked = slack.calls["conversations.replies"]
        slack.now += timedelta(minutes=16)
        scheduler.run_due(("access", "content"))
        del slack.messages["CPUB"][gone]
        for _ in range(8):
            slack.now += timedelta(minutes=15)
            scheduler.run_due(("access", "content"))
        scope = store.resolve_scope(Caller(person, Grant(private=True)))
        assert not store.items(scope, [f"slack:msg:CPUB/{gone}"])
        assert slack.calls["conversations.replies"] == asked + 1    # nothing is sent while Slack says wait


def test_waiting_for_our_own_pace_does_not_block_other_threads(slack):
    held = []

    def sleep(seconds):
        held.append(connector.api._lock.locked())
        slack.sleep(seconds)

    connector = slack.connector(sleep=sleep)
    for _ in range(51):
        connector.api.call("conversations.info", channel="CPUB")
    assert held == [False]


# Events

def test_message_events_add_edit_and_delete(slack):
    connector, mirror = synced(slack)
    stamp = ts(NOW)
    new = {"type": "message", "channel": "CPUB", "user": "UBEN", "text": "v1", "ts": stamp}
    mirror.run(connector.on_event(event(new, at=stamp)))
    assert mirror.bodies() == ["v1"]
    changed = {"type": "message", "subtype": "message_changed", "channel": "CPUB",
               "message": new | {"text": "v2", "edited": {"ts": ts(NOW, 500)}}}
    mirror.run(connector.on_event(event(changed, at=ts(NOW, 500))))
    assert mirror.bodies() == ["v2"]
    mirror.run(connector.on_event(event(new, at=stamp)))        # delivered again, late
    assert mirror.bodies() == ["v2"]
    slack.now += timedelta(seconds=5)
    deleted = {"type": "message", "subtype": "message_deleted", "channel": "CPUB", "deleted_ts": stamp}
    mirror.run(connector.on_event(event(deleted, at=ts(slack.now))))
    mirror.run(connector.on_event(event(new, at=stamp)))
    mirror.run(connector.on_event(event(changed, at=ts(NOW, 500))))
    assert mirror.bodies() == []


def test_leave_event_wins_over_a_lagging_member_list(slack):
    connector, mirror = synced(slack)
    slack.now += timedelta(seconds=1)
    left = {"type": "member_left_channel", "channel": "CPRIV", "user": "UASHA"}
    mirror.run(connector.on_event(event(left)))     # the fake still lists UASHA
    assert mirror.readers("CPRIV") == set()


def test_repeated_join_event_cannot_reopen_access(slack):
    slack.members["CPRIV"].append("UBEN")
    connector, mirror = synced(slack)
    assert "UBEN" in mirror.readers("CPRIV")
    slack.members["CPRIV"].remove("UBEN")
    slack.now += timedelta(seconds=1)
    joined = {"type": "member_joined_channel", "channel": "CPRIV", "user": "UBEN"}
    mirror.run(connector.on_event(event(joined)))
    assert mirror.readers("CPRIV") == {"UASHA"}


def test_conversion_to_private_wins_over_lagging_channel_info(slack):
    connector, mirror = synced(slack)
    slack.now += timedelta(seconds=1)
    mirror.run(connector.on_event(event(
        {"type": "message", "subtype": "channel_convert_to_private", "channel": "CPUB"})))
    assert mirror.readers("CPUB") == {"UASHA", "UGUS"}


def test_when_state_cannot_be_read_after_an_event_nobody_has_access(slack):
    connector, mirror = synced(slack)
    slack.now += timedelta(seconds=1)
    slack.fail["conversations.info"] = "internal_error"
    mirror.run(connector.on_event(event(
        {"type": "member_left_channel", "channel": "CPRIV", "user": "UBEN"})))
    assert mirror.readers("CPRIV") == set()
    slack.fail.clear()
    slack.now += timedelta(minutes=1)
    mirror.run(connector.access(sweep=False))
    assert mirror.readers("CPRIV") == {"UASHA"}


def test_channel_id_change_moves_the_channel_and_rereads_it(slack):
    slack.post("CPRIV", "deal")
    connector, mirror = synced(slack)
    slack.now += timedelta(minutes=1)
    for part in (slack.channels, slack.members, slack.messages):
        part["CNEW"] = part.pop("CPRIV")
    slack.channels["CNEW"] = slack.channels["CNEW"] | {"id": "CNEW", "is_ext_shared": True}
    mirror.run(connector.on_event(event(
        {"type": "channel_id_changed", "old_channel_id": "CPRIV", "new_channel_id": "CNEW"})))
    assert "slack:channel:CPRIV" not in mirror.containers and mirror.readers("CNEW") == {"UASHA"}
    mirror.run(mirror.sync(connector))
    assert [i.container_id for i in mirror.items.values()] == ["slack:channel:CNEW"]


def test_removing_the_bot_or_the_channel_deletes_the_copy(slack):
    for body in ({"type": "channel_deleted", "channel": "CPUB"}, {"type": "channel_left", "channel": "CPUB"},
                 {"type": "member_left_channel", "channel": "CPUB", "user": "UBOT"}):
        connector, mirror = synced(slack)
        mirror.run(connector.on_event(event(body)))
        assert "slack:channel:CPUB" not in mirror.containers


def test_user_change_deactivates_and_an_older_event_does_not_undo_it(slack):
    connector, mirror = synced(slack)
    gone = slack.users["UASHA"] | {"deleted": True, "updated": 9}
    mirror.run(connector.on_event(event({"type": "user_change", "user": gone})))
    assert "UASHA" not in mirror.readers("CPUB")
    assert list(connector.on_event(event({"type": "user_change", "user": slack.users["UASHA"]}))) == []


def message(channel, text="x"):
    return event({"type": "message", "channel": channel, "user": "UASHA", "text": text, "ts": ts(NOW)})


def test_messages_wait_for_the_first_sync_of_this_process(slack):
    _, mirror = synced(slack)
    connector = slack.connector()                       # a new process
    assert list(connector.on_event(message("CPRIV"))) == []
    mirror.run(mirror.sync(connector))
    batches = list(connector.on_event(message("CPRIV")))
    assert batches[0].containers and batches[1].items
    assert list(connector.on_event(message("CNOWHERE"))) == []


# Socket Mode

def envelope(n, body, eid=None):
    return {"type": "events_api", "envelope_id": f"e{n}", "payload": event(body, eid or f"Ev{n}")}


def test_events_are_acknowledged_only_after_they_were_applied(slack):
    stop, message = threading.Event(), {"type": "message", "channel": "CPUB", "user": "UBEN", "text": "hi",
                                        "ts": ts(NOW)}
    socket = FakeSocket({"type": "hello"}, envelope(1, message), then=stop.set)
    slack.sockets = [socket]
    batches = synced(slack)[0].listen(stop)
    for batch in batches:
        if batch.items:
            assert socket.acks == []
            break
    list(batches)
    assert socket.acks == ["e1"]


def test_redelivered_event_after_a_reconnect_is_only_acknowledged(slack):
    stop, message = threading.Event(), {"type": "message", "channel": "CPUB", "user": "UBEN", "text": "hi",
                                        "ts": ts(NOW)}
    first = FakeSocket(envelope(1, message), {"type": "disconnect", "reason": "refresh_requested"})
    second = FakeSocket(envelope(2, message, "Ev1"), then=stop.set)
    slack.sockets = [first, second]
    batches = list(synced(slack)[0].listen(stop))
    assert sum(len(b.items) for b in batches) == 1
    assert first.acks == ["e1"] and second.acks == ["e2"]


def test_event_that_was_not_applied_is_not_acknowledged(slack):
    socket = FakeSocket(envelope(1, {"type": "message", "channel": "CPUB", "user": "UBEN", "text": "hi",
                                     "ts": ts(NOW)}))
    slack.sockets = [socket]
    batches = synced(slack)[0].listen(threading.Event())
    next(b for b in batches if b.items)
    batches.close()
    assert socket.acks == []


def test_a_dropped_connection_is_reopened_but_a_bad_token_is_reported(slack):
    stop = threading.Event()
    stop.wait = lambda seconds: False
    slack.sockets = [FakeSocket(ConnectionResetError()), FakeSocket(then=stop.set)]
    list(slack.connector().listen(stop))
    assert slack.sockets == []
    slack.fail["apps.connections.open"] = "invalid_auth"
    with pytest.raises(SlackError):
        list(slack.connector().listen(threading.Event()))


def test_errors_and_manifest_reveal_and_request_no_more_than_needed(slack):
    slack.fail["auth.test"] = "invalid_auth"
    with pytest.raises(SlackError) as error:
        list(slack.connector().sync(None, lambda container: 1))
    assert "xoxb" not in str(error.value)
    manifest = json.loads(files("indexer.connectors").joinpath("slack_manifest.json").read_text())
    assert set(manifest["oauth_config"]["scopes"]) == {"bot"}
    assert set(manifest["oauth_config"]["scopes"]["bot"]) == {
        "channels:read", "channels:history", "groups:read", "groups:history", "users:read",
        "users:read.email"}
    assert manifest["settings"]["socket_mode_enabled"]


# The setup check

SCOPES = ["channels:history", "channels:read", "groups:history", "groups:read", "users:read",
          "users:read.email"]


def missing(scope):
    return {"error": "missing_scope", "needed": scope, "provided": "users:read"}


@pytest.mark.parametrize("method, scope", [
    ("users.list", "users:read"), ("users.conversations", "groups:read"),
    ("conversations.history", "channels:history")])
def test_the_setup_check_names_the_missing_permission(slack, method, scope):
    slack.fail[method] = missing(scope)
    with pytest.raises(SlackError) as error:
        slack.connector().check()
    assert error.value.needed == scope and scope in str(error.value) and "xoxb" not in str(error.value)


def test_the_setup_check_reads_history_of_each_kind_of_channel_the_app_is_in(slack):
    slack.fail["conversations.history", "CPRIV"] = missing("groups:history")
    with pytest.raises(SlackError, match="groups:history"):
        slack.connector().check()


def test_the_setup_check_compares_the_tokens_scopes_before_the_app_is_in_any_channel(slack):
    slack.members = {cid: [] for cid in slack.channels}
    slack.scopes = [s for s in SCOPES if s not in ("groups:history", "users:read.email")]
    with pytest.raises(SlackError) as error:
        slack.connector().check()
    assert error.value.needed == "groups:history"
    slack.scopes = SCOPES
    assert slack.connector().check() == []
    with pytest.raises(SlackError, match="im:history"):
        slack.connector(direct_messages=True).check()


def test_without_the_email_scope_setup_warns_of_what_will_not_work(slack):
    slack.scopes = [s for s in SCOPES if s != "users:read.email"]
    [note] = slack.connector().check()
    assert "users:read.email" in note and "indexer people link" in note


def test_the_setup_check_says_when_history_could_not_be_tried(slack):
    assert slack.connector().check() == []
    assert slack.calls["conversations.history"] == 2
    slack.members = {cid: [] for cid in slack.channels}
    [note] = slack.connector().check()
    assert "channels:history" in note and "groups:history" in note and "not checked" in note


def test_a_history_read_that_fails_is_not_reported_as_a_missing_channel(slack):
    slack.fail["conversations.history", "CPRIV"] = "fatal_error"
    [note] = slack.connector().check()
    assert "groups:history not checked" in note and "could not be read" in note


def test_only_scope_names_are_taken_from_slacks_answer(slack):
    slack.fail["users.list"] = missing("xoxb-123-secret")
    with pytest.raises(SlackError) as error:
        slack.connector().check()
    assert "secret" not in str(error.value) and not error.value.needed


def test_a_sync_reports_the_missing_permission_of_a_channel(slack):
    slack.fail["conversations.history", "CPRIV"] = missing("groups:history")
    mirror = Mirror()
    assert "needs groups:history" in mirror.try_run(mirror.sync(slack.connector()))


# An admin's exclusion follows a channel whose id changes

def id_change(new="CNEW"):
    return event({"type": "channel_id_changed", "old_channel_id": "CPRIV", "new_channel_id": new})


def test_an_id_change_event_names_the_former_id(slack):
    connector, mirror = synced(slack)
    slack.now += timedelta(minutes=1)
    slack.change_id("CPRIV", "CNEW")
    mirror.run(connector.on_event(id_change()))
    assert mirror.former == {"slack:channel:CNEW": "slack:channel:CPRIV"}
    assert mirror.readers("CNEW") == {"UASHA"}


@pytest.mark.parametrize("error", ["channel_not_found", "internal_error"])
def test_the_former_id_is_sent_even_if_the_new_channel_cannot_be_read_yet(slack, error):
    connector, mirror = synced(slack)
    slack.now += timedelta(minutes=1)
    slack.change_id("CPRIV", "CNEW")
    slack.fail["conversations.info"] = error
    mirror.run(connector.on_event(id_change()))
    assert mirror.former == {"slack:channel:CNEW": "slack:channel:CPRIV"}
    assert mirror.readers("CNEW") == set()


def test_a_missed_id_change_is_recognised_by_creation_time_and_creator(slack):
    slack.post("CPRIV", "deal")
    _, mirror = synced(slack)
    slack.change_id("CPRIV", "CNEW")
    slack.channel("COTHER", "other", ["UBOT"], private=True)
    slack.now += timedelta(minutes=20)
    batches = mirror.sync(slack.connector())
    for batch in batches:           # interrupted right after the old channel is gone
        mirror.apply(batch)
        if batch.all_containers:
            break
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.former == {"slack:channel:CNEW": "slack:channel:CPRIV"}
    assert mirror.bodies() == ["deal"]


def test_an_event_message_waits_until_the_former_id_was_checked(slack):
    connector, mirror = synced(slack)
    slack.now += timedelta(minutes=20)
    slack.change_id("CPRIV", "CNEW")        # and its event is lost
    text = slack.post("CNEW", "new terms", ago=timedelta(0))
    mirror.run(connector.on_event(message("CNEW", "new terms")))
    mirror.run(connector.access(sweep=False))           # listing it does not check it
    mirror.run(connector.on_event(message("CNEW", "new terms")))
    assert mirror.bodies() == []
    slack.now += timedelta(minutes=1)
    seen = []
    for batch in mirror.sync(connector):
        mirror.apply(batch)
        seen += [i.body for i in batch.items]
        assert not seen or mirror.former == {"slack:channel:CNEW": "slack:channel:CPRIV"}
    assert seen == ["new terms"] and text in slack.messages["CNEW"]


def test_an_event_message_waits_until_the_former_id_is_stored(slack):
    connector, mirror = synced(slack)
    slack.change_id("CPRIV", "CNEW")
    slack.now += timedelta(minutes=20)
    for batch in mirror.sync(connector):
        if any(c.formerly for c in batch.containers):       # sent, but not applied yet
            assert list(connector.on_event(message("CNEW"))) == []
        mirror.apply(batch)
    assert list(connector.on_event(message("CNEW")))


def test_messages_follow_an_id_change_event_at_once(slack):
    connector, mirror = synced(slack)
    slack.change_id("CPRIV", "CNEW")
    slack.now += timedelta(minutes=1)
    mirror.run(connector.on_event(id_change()))
    mirror.run(connector.on_event(event({"type": "message", "channel": "CNEW", "user": "UASHA",
                                         "text": "hello", "ts": ts(slack.now)}, "Ev2", ts(slack.now))))
    assert mirror.bodies() == ["hello"]


def test_a_new_channel_is_imported_by_the_next_sync(slack):
    connector, mirror = synced(slack)
    slack.now += timedelta(minutes=5)
    slack.channel("CFRESH", "fresh")
    slack.post("CFRESH", "first words", ago=timedelta(minutes=1))
    mirror.run(mirror.sync(connector))
    assert mirror.bodies() == ["first words"] and mirror.former == {}


def without_channel(slack, cid):
    """The channel's data, taken out of the workspace."""
    return [part.pop(cid) for part in (slack.channels, slack.members, slack.messages)]


def put_back(slack, cid, taken):
    for part, value in zip((slack.channels, slack.members, slack.messages), taken, strict=True):
        part[cid] = value


@pytest.mark.parametrize("away, linked", [(1, True), (89, True), (91, False)])
def test_a_vanished_channel_is_remembered_for_ninety_days(slack, away, linked):
    slack.post("CPRIV", "deal")
    _, mirror = synced(slack)
    taken = without_channel(slack, "CPRIV")
    slack.now += timedelta(minutes=20)
    mirror.run(mirror.sync(slack.connector()))          # sees neither id
    put_back(slack, "CPRIV", taken)
    slack.change_id("CPRIV", "CNEW")
    slack.now += away * DAY
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.former == ({"slack:channel:CNEW": "slack:channel:CPRIV"} if linked else {})
    assert mirror.bodies() == ["deal"]


def test_the_newest_thousand_vanished_channels_are_remembered(slack):
    _, mirror = synced(slack)
    state = json.loads(mirror.cursor)
    long_ago = NOW.timestamp() - 3600
    state["gone"] = {f"COLD{n}": [[n + 1, "UX"], long_ago + n] for n in range(1000)}
    mirror.cursor = json.dumps(state)
    without_channel(slack, "CPRIV")
    slack.now += timedelta(minutes=20)
    mirror.run(mirror.sync(slack.connector()))
    gone = json.loads(mirror.cursor)["gone"]
    assert len(gone) == 1000 and "CPRIV" in gone and "COLD0" not in gone and "COLD1" in gone


def test_every_vanished_channel_that_matches_is_named(slack):
    slack.channel("CTWIN", "twin", private=True)
    slack.channels["CTWIN"]["created"] = slack.channels["CPRIV"]["created"]     # made by a script, say
    _, mirror = synced(slack)
    without_channel(slack, "CTWIN")
    slack.change_id("CPRIV", "CNEW")
    slack.now += timedelta(minutes=20)
    sent = [c.formerly for b in mirror.run(mirror.sync(slack.connector())) for c in b.containers]
    assert set(sent) == {"slack:channel:CPRIV", "slack:channel:CTWIN"}


def test_a_channel_that_comes_back_is_not_its_own_former_channel(slack):
    slack.post("CPRIV", "deal")
    _, mirror = synced(slack)
    taken = without_channel(slack, "CPRIV")
    slack.now += timedelta(minutes=20)
    mirror.run(mirror.sync(slack.connector()))
    put_back(slack, "CPRIV", taken)
    slack.now += timedelta(minutes=20)
    mirror.run(mirror.sync(slack.connector()))
    assert mirror.former == {} and mirror.bodies() == ["deal"]
    assert json.loads(mirror.cursor)["gone"] == {}


@pytest.mark.parametrize("gap", [False, True])
def test_an_exclusion_survives_a_missed_id_change_in_the_real_store(slack, tmp_path, gap):
    slack.post("CPRIV", "deal")
    rules = AdminRules(excluded_containers=frozenset({"slack:channel:CPRIV"}))
    connector = slack.connector()
    with closing(SqliteStore(tmp_path / "s.db", admin=rules, clock=lambda: slack.now)) as store:
        def run(batches):
            for batch in batches:
                store.apply(batch)
                person = store.person_of("slack:user:UASHA")
                if person:
                    scope = store.resolve_scope(Caller(person, Grant(private=True)))
                    ids = [f"slack:msg:{c}/{m}" for c, posts in slack.messages.items() for m in posts]
                    assert not store.items(scope, ids)

        def sync():
            run(connector.sync(store.cursor("slack"), store.incarnation, store.reply_threads))
        sync()
        slack.now += timedelta(minutes=20)
        if gap:
            taken = without_channel(slack, "CPRIV")
            sync()
            put_back(slack, "CPRIV", taken)
            slack.now += timedelta(minutes=20)
        slack.change_id("CPRIV", "CNEW")
        stamp = slack.post("CNEW", "new terms", ago=timedelta(0))
        run(connector.on_event(event({"channel": "CNEW"} | slack.messages["CNEW"][stamp], at=stamp)))
        sync()
        assert store.incarnation("slack:channel:CNEW") is not None


# One failure does not stop the rest

@pytest.mark.parametrize("error", ["internal_error", "channel_is_limited_access", "missing_scope"])
def test_one_failing_channel_does_not_stop_the_others_and_is_retried(slack, error):
    for n in range(4):
        slack.channel(f"C{n}", f"c{n}")
        slack.post(f"C{n}", f"old {n}", ago=(10 + n) * DAY)
    slack.fail["conversations.history", "C1"] = error
    mirror = Mirror()
    failure = mirror.try_run(mirror.sync(slack.connector()))
    assert "C1" in failure and error in failure and "C2" not in failure and "deal" not in failure
    assert mirror.bodies() == ["old 0", "old 2", "old 3"]
    slack.now += timedelta(hours=1)
    slack.post("C3", "new 3", ago=timedelta(minutes=1))
    assert "C1" in mirror.try_run(mirror.sync(slack.connector()))
    assert "new 3" in mirror.bodies()
    slack.fail.clear()
    mirror.run(mirror.sync(slack.connector()))
    assert "old 1" in mirror.bodies()


@pytest.mark.parametrize("error", ["invalid_auth", "token_revoked", "ratelimited"])
def test_login_errors_and_rate_limits_stop_the_run(slack, error):
    slack.post("CPUB", "a")
    slack.post("CPRIV", "b")
    slack.fail["conversations.history"] = error
    with pytest.raises(SlackError):
        list(slack.connector().sync(None, lambda container: 1))
    assert slack.calls["conversations.history"] <= 5       # one channel's tries


def test_when_slack_itself_is_down_the_run_stops_early(slack):
    connector, _ = synced(slack)
    slack.now += timedelta(hours=1)
    slack.fail["conversations.members"] = slack.fail["auth.test"] = "internal_error"
    slack.channels["CPUB"]["name"] = slack.channels["CPRIV"]["name"] = "renamed"
    with pytest.raises(SlackError):
        list(connector.sync(json.dumps({}), lambda container: 1))
    assert slack.calls["conversations.members"] <= 2 + 5


def test_a_failing_thread_is_skipped_reported_and_retried(slack):
    bad = slack.post("CPUB", "bad root", ago=20 * DAY)
    slack.post("CPUB", "bad reply", thread=bad, ago=19 * DAY)
    good = slack.post("CPUB", "good root", ago=30 * DAY)
    slack.post("CPUB", "good reply", thread=good, ago=29 * DAY)
    slack.fail["conversations.replies", "CPUB", bad] = "fatal_error"
    mirror = Mirror()
    assert "CPUB" in mirror.try_run(mirror.sync(slack.connector()))
    assert mirror.bodies() == ["bad root", "good reply", "good root"]
    slack.now += timedelta(minutes=5)
    assert "CPUB" in mirror.try_run(mirror.sync(slack.connector()))
    slack.fail.clear()
    slack.now += timedelta(minutes=5)
    assert mirror.try_run(mirror.sync(slack.connector())) is None
    assert "bad reply" in mirror.bodies()


def test_a_message_that_cannot_be_parsed_is_skipped_and_reported(slack):
    slack.post("CPUB", "fine")
    odd = slack.post("CPUB", "odd", ago=timedelta(days=9), edited="not an object")
    mirror = Mirror()
    assert "CPUB" in mirror.try_run(mirror.sync(slack.connector()))
    assert mirror.bodies() == ["fine"]
    slack.now += timedelta(minutes=5)
    assert "CPUB" in mirror.try_run(mirror.sync(slack.connector()))
    del slack.messages["CPUB"][odd]["edited"]
    slack.now += timedelta(minutes=5)
    assert mirror.try_run(mirror.sync(slack.connector())) is None
    assert mirror.bodies() == ["fine", "odd"]


def test_access_reports_an_unreadable_reader_list_after_checking_the_rest(slack):
    _, mirror = synced(slack)
    slack.now += timedelta(minutes=1)
    slack.fail["conversations.members", "CPRIV"] = "internal_error"
    slack.members["CPUB"].remove("UGUS")
    failure = mirror.try_run(slack.connector().access(sweep=False))
    assert "CPRIV" in failure and "CPUB" not in failure
    assert mirror.readers("CPRIV") == set() and "UGUS" not in mirror.readers("CPUB")


def test_a_malformed_account_does_not_stop_the_user_list(slack):
    slack.users["UODD"] = person("UODD", "Odd") | {"profile": "none"}
    mirror = Mirror()
    assert "UODD" in mirror.try_run(slack.connector().access(sweep=False))
    assert mirror.readers("CPRIV") == {"UASHA"} and "slack:user:UODD" not in mirror.people


def test_a_channel_the_bot_was_just_removed_from_is_not_a_failure(slack):
    slack.post("CPRIV", "deal")
    mirror = Mirror()
    for batch in (run := mirror.sync(slack.connector())):
        mirror.apply(batch)
        if len(mirror.containers) == 2:
            slack.members["CPRIV"].remove("UBOT")
            slack.fail["conversations.history", "CPRIV"] = "not_in_channel"
            break
    assert mirror.try_run(run) is None


# What is unfinished

def test_channels_still_importing_are_counted(slack):
    assert channels_importing(None) is None
    slack.page = 1
    for n in range(5):
        slack.post("CPUB", f"m{n}", ago=timedelta(hours=n + 1))
    mirror, counts = Mirror(), []
    for batch in mirror.sync(slack.connector()):
        mirror.apply(batch)
        counts += [channels_importing(batch.cursor)] if batch.cursor else []
    assert counts[0] == 2 and counts[-1] == 0 and 1 in counts
    slack.now += 2 * DAY
    for batch in mirror.sync(slack.connector()):
        assert not batch.cursor or channels_importing(batch.cursor) == 0      # a re-read is not an import


def test_a_sweep_over_budget_says_so_and_continues_next_time(slack):
    slack.page = 1
    for cid in ("CPUB", "CPRIV"):
        for n in range(100):
            slack.post(cid, f"{cid} {n}", ago=timedelta(hours=n + 1))
    _, mirror = synced(slack, budget=timedelta(hours=1))
    for cid in ("CPUB", "CPRIV"):
        for stamp in sorted(slack.messages[cid])[:3]:
            del slack.messages[cid][stamp]
    connector, failures = slack.connector(budget=timedelta(minutes=1)), []
    slack.calls.clear()
    while failure := mirror.try_run(connector.access()):
        failures.append(failure)
        assert len(failures) < 9
    assert "sweep" in failures[0] and "2 of 2" in failures[0]
    assert len(mirror.items) == 194
    assert slack.calls["conversations.history"] < 230       # nothing was read twice


def test_a_failing_channel_does_not_end_the_sweep(slack):
    slack.post("CPRIV", "deal")
    stamps = [slack.post("CPUB", f"m{n}") for n in range(2)]
    connector, mirror = synced(slack)
    slack.fail["conversations.history", "CPRIV"] = "internal_error"
    for left, stamp in zip((2, 1), stamps, strict=True):
        del slack.messages["CPUB"][stamp]
        slack.now += timedelta(minutes=1)
        assert "CPRIV" in mirror.try_run(connector.access())
        assert len(mirror.items) == left


# Deleted replies whose events were lost

def resync(slack, mirror, after=timedelta(hours=25)):
    slack.now += after
    slack.calls.clear()
    return mirror.run(mirror.sync(slack.connector()))


def test_the_only_reply_of_a_thread_is_removed_when_its_deletion_was_missed(slack):
    root = slack.post("CPUB", "lunch?", ago=20 * DAY)
    reply = slack.post("CPUB", "password is hunter2", thread=root, ago=19 * DAY)
    for n in range(30):
        slack.post("CPUB", f"plain {n}", ago=(n + 1) * DAY)
    _, mirror = synced(slack)
    del slack.messages["CPUB"][reply]
    batches = resync(slack, mirror)
    assert "password is hunter2" not in mirror.bodies() and len(mirror.items) == 31
    assert slack.calls["conversations.replies"] == 0
    assert len([s for b in batches for s in b.scans if s.thread_id]) == 1     # none for plain messages


def test_replies_go_with_a_root_that_vanished(slack):
    root = slack.post("CPUB", "lunch?", ago=20 * DAY)
    slack.post("CPUB", "password is hunter2", thread=root, ago=19 * DAY)
    slack.post("CPUB", "plain", ago=20 * DAY)
    _, mirror = synced(slack)
    slack.messages["CPUB"] = {k: m for k, m in slack.messages["CPUB"].items() if m["text"] == "plain"}
    resync(slack, mirror)
    assert mirror.bodies() == ["plain"]
    assert slack.calls["conversations.replies"] == 1
    resync(slack, mirror)
    assert slack.calls["conversations.replies"] == 0        # asked only once


def test_recent_threads_are_corrected_by_the_next_poll(slack):
    first, second = (slack.post("CPUB", f"root {n}", ago=timedelta(hours=9 + n)) for n in range(2))
    replies = [slack.post("CPUB", "secret", thread=t, ago=timedelta(hours=8)) for t in (first, second)]
    _, mirror = synced(slack)
    for stamp in (*replies, second):
        del slack.messages["CPUB"][stamp]
    resync(slack, mirror, timedelta(minutes=16))
    assert mirror.bodies() == ["root 0"]


def test_replies_stay_when_only_the_root_is_gone(slack):
    root = slack.post("CPUB", "root", ago=5 * DAY)
    slack.post("CPUB", "still here", thread=root, ago=4 * DAY)
    _, mirror = synced(slack)
    del slack.messages["CPUB"][root]
    resync(slack, mirror)
    assert mirror.bodies() == ["still here"]


def test_replies_stay_while_a_vanished_root_cannot_be_checked(slack):
    root = slack.post("CPUB", "root", ago=5 * DAY)
    reply = slack.post("CPUB", "unclear", thread=root, ago=4 * DAY)
    _, mirror = synced(slack)
    del slack.messages["CPUB"][root], slack.messages["CPUB"][reply]
    slack.fail["conversations.replies", "CPUB", root] = "internal_error"
    slack.now += 2 * DAY
    assert "CPUB" in mirror.try_run(
        mirror.sync(slack.connector()))
    assert mirror.bodies() == ["unclear"]
    slack.fail.clear()
    resync(slack, mirror, timedelta(minutes=5))
    assert mirror.bodies() == []


def test_a_reply_stored_by_an_event_is_removed_with_its_vanished_root(slack):
    connector, mirror = synced(slack)
    root = ts(NOW - 9 * DAY)
    mirror.run(connector.on_event(event({"type": "message", "channel": "CPUB", "user": "UBEN", "text": "psst",
                                         "ts": ts(NOW), "thread_ts": root})))
    assert mirror.bodies() == ["psst"]
    resync(slack, mirror)
    assert mirror.bodies() == []


def test_the_scheduler_gives_sync_what_it_needs_to_remove_lost_replies(slack, tmp_path):
    """With the real store and scheduler, so that an argument that is not passed on is noticed."""
    slack.now = datetime.now(UTC)
    alone, vanished = (slack.post("CPUB", f"root {n}", ago=(9 + n) * DAY) for n in range(2))
    for root in (alone, vanished):
        slack.post("CPUB", "password is hunter2", thread=root, ago=8 * DAY)
    path, connector = tmp_path / "s.db", slack.connector()
    store = SqliteStore(path, clock=lambda: slack.now)
    scheduler = Scheduler(path, store, {"slack": lambda: connector}, clock=lambda: slack.now)

    def bodies():
        with closing(sqlite3.connect(path)) as db:
            return sorted(row[0] for row in db.execute("SELECT body FROM items"))

    assert scheduler.run_once() and len(bodies()) == 4
    slack.messages["CPUB"] = {alone: slack.messages["CPUB"][alone]}
    slack.now += timedelta(hours=25)
    assert scheduler.run_once() and bodies() == ["root 0"]


def test_stored_threads_are_looked_up_once_per_channel_and_run(slack):
    slack.page = 1
    for n in range(5):
        slack.post("CPUB", f"m{n}", ago=(n + 1) * DAY)
    asked = []
    lookup = lambda container: asked.append(container) or set()  # noqa: E731
    list(slack.connector().sync(None, lambda container: 1, lookup))
    assert sorted(asked) == ["slack:channel:CPRIV", "slack:channel:CPUB"]
