"""Behaviour of the store, then a randomised comparison with an answer worked out separately."""

from __future__ import annotations

import random
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from indexer.models import (
    AccessHealth,
    Acl,
    AdminRules,
    Caller,
    Change,
    Container,
    Grant,
    Item,
    Link,
    Principal,
    Ref,
    Scan,
    Scope,
    SyncBatch,
)
from indexer.store import SqliteStore

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
ALL = Grant(private=True)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class CopyIndex:
    """Mirrors the chunks it is given, and checks the promises ChunkIndex makes about rows."""

    def create(self, db):
        db.execute(
            "CREATE TABLE IF NOT EXISTS copy_chunks(id INTEGER PRIMARY KEY, container_id, kind,"
            " updated_at, prefix, text)"
        )

    def remove(self, db, chunks):
        for c in chunks:
            row = db.execute("SELECT container_id, prefix, text FROM chunks WHERE id=?", (c.id,)).fetchone()
            assert row == (c.container_id, c.prefix, c.text)
            assert db.execute("SELECT 1 FROM items WHERE id=?", (c.item_id,)).fetchone()
            assert db.execute("DELETE FROM copy_chunks WHERE id=?", (c.id,)).rowcount == 1

    def add(self, db, chunks):
        for c in chunks:
            db.execute(
                "INSERT INTO copy_chunks SELECT c.id, i.container_id, i.kind, i.updated_at, c.prefix,"
                " c.text FROM chunks c JOIN items i ON i.id=c.item_id WHERE c.id=?",
                (c.id,),
            )
            assert db.execute("SELECT text FROM copy_chunks WHERE id=?", (c.id,)).fetchone() == (c.text,)

    def search(self, db, scope, query, limit, filters=None):
        return []


def words_as_refs(item):
    return [Ref("mentions", w[1:]) for w in item.body.split() if w.startswith("@")] + [
        Ref("mentions", url, "recorded") for url in item.properties.get("linked_urls", ())
    ]


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    with SqliteStore(tmp_path / "x.db", [CopyIndex()], AdminRules(), words_as_refs, clock=clock) as s:
        yield s


def user(id, **kw):
    return Principal(id, id.split(":")[0], "user", id, **kw)


def group(id, **kw):
    return Principal(id, id.split(":")[0], "group", id, **kw)


def box(id, *principals, mode="restricted", at=NOW, complete=True, name=None):
    return Container(
        id, id.split(":")[0], "channel", name or id, Acl(mode, frozenset(principals), at, complete)
    )


def msg(id, container="s:c", body="hello", **kw):
    kw = {"kind": "message", "title": "", "created_at": NOW, "updated_at": NOW} | kw
    return Item(id, id.split(":")[0], container, body=body, **kw)


def batch(at=NOW, source="s", **kw):
    return SyncBatch(source, at, **kw)


def sees(store, principal, grant=ALL, **kw):
    return store.resolve_scope(Caller(store.person_of(principal) or "person:?", grant, **kw)).containers


def scope(store, principal="s:a"):
    return store.resolve_scope(Caller(store.person_of(principal), ALL))


def dump(store):
    """Every stored row, without chunk ids."""
    with store._snapshot() as db:  # opening a connection for each dump would take most of the test time
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        skip = {"chunks": 1, "copy_chunks": 1}
        return {
            t: sorted((tuple(r)[skip.get(t, 0) :] for r in db.execute(f"SELECT * FROM {t}")), key=repr)
            for (t,) in tables.fetchall()
        }


def fill(store, **kw):
    """Person s:a reads s:c; person s:b reads s:hidden; both read s:both."""
    store.apply(
        batch(
            principals=[user("s:a"), user("s:b")],
            containers=[box("s:c", "s:a"), box("s:hidden", "s:b"), box("s:both", "s:a", "s:b")],
            **kw,
        )
    )


# --- access -----------------------------------------------------------------------------------------


def test_members_acl_excludes_guests_and_inactive_people(store):
    store.apply(
        batch(
            principals=[
                user("s:a"),
                user("s:guest", is_member=False),
                user("s:gone", active=False),
                user("s:invited", is_member=False),
                user("g:a"),
            ],
            containers=[box("s:open", "s:invited", "s:gone", mode="members")],
        )
    )
    assert {p for p in ("s:a", "s:guest", "s:gone", "s:invited", "g:a") if sees(store, p)} == {
        "s:a",
        "s:invited",
    }


def test_incomplete_acl_is_readable_by_nobody(store):
    store.apply(
        batch(
            principals=[user("s:a")],
            containers=[box("s:1", "s:a", complete=False), box("s:2", mode="members", complete=False)],
        )
    )
    assert sees(store, "s:a") == frozenset()


def test_unknown_person_sees_nothing(store):
    store.apply(batch(principals=[user("s:a")], containers=[box("s:1", mode="members")]))
    for person in ("person:?", "person:s:nobody", "", "s:a"):
        assert store.resolve_scope(Caller(person, ALL)).containers == frozenset()


def test_nested_groups_and_cycles(store):
    store.apply(
        batch(
            principals=[user("s:a"), user("s:b")],
            containers=[box("s:1", "s:g1")],
            members={"s:g1": ["s:g2"], "s:g2": ["s:g3", "s:a"], "s:g3": ["s:g1", "s:b"]},
        )
    )
    assert sees(store, "s:a") == sees(store, "s:b") == {"s:1"}
    store.apply(batch(members={"s:g2": ["s:g3"]}))
    assert sees(store, "s:a") == frozenset()
    assert sees(store, "s:b") == {"s:1"}


def test_unreadable_member_list_removes_access_until_a_full_list_arrives(store):
    store.apply(
        batch(
            principals=[user("s:a")],
            containers=[box("s:1", "s:g")],
            members={"s:g": ["s:inner"], "s:inner": ["s:a"]},
        )
    )
    for unreadable in ("s:g", "s:inner"):
        store.apply(batch(members={unreadable: None}))
        assert sees(store, "s:a") == frozenset()
        store.apply(batch(members={"s:g": ["s:inner"], "s:inner": ["s:a"]}))
        assert sees(store, "s:a") == {"s:1"}


def test_inactive_group_gives_no_access(store):
    store.apply(
        batch(
            principals=[user("s:a"), group("s:g")], containers=[box("s:1", "s:g")], members={"s:g": ["s:a"]}
        )
    )
    assert sees(store, "s:a") == {"s:1"}
    store.apply(batch(principals=[group("s:g", active=False)]))
    assert sees(store, "s:a") == frozenset()


def test_grant_session_and_admin_rules_only_narrow(tmp_path, clock):
    admin = AdminRules(frozenset({"x"}), frozenset({"s:legal"}))
    with SqliteStore(tmp_path / "x.db", [], admin, clock=clock) as store:
        store.apply(
            batch(
                principals=[user("s:a", email="a@co", email_verified=True)],
                containers=[
                    box("s:open", mode="members"),
                    box("s:legal", mode="members"),
                    box("s:priv", "s:a"),
                    box("s:other", "s:b"),
                ],
            )
        )
        store.apply(
            batch(
                source="g",
                principals=[user("g:a", email="a@co", email_verified=True)],
                containers=[box("g:repo", mode="members")],
            )
        )
        store.apply(
            batch(
                source="x",
                principals=[user("x:a", email="a@co", email_verified=True)],
                containers=[box("x:1", mode="members")],
            )
        )
        assert sees(store, "s:a", Grant()) == {"s:open", "g:repo"}
        assert sees(store, "s:a", ALL) == {"s:open", "g:repo", "s:priv"}
        assert sees(store, "s:a", Grant(containers=frozenset({"s:priv", "s:other", "s:legal"}))) == {
            "s:open",
            "g:repo",
            "s:priv",
        }
        assert sees(store, "s:a", Grant(frozenset({"g"}), containers=frozenset({"s:priv"}))) == {"g:repo"}
        assert sees(store, "s:a", ALL, session_sources=frozenset({"s"})) == {"s:open", "s:priv"}
        assert sees(store, "s:a", Grant(frozenset())) == frozenset()


def test_old_access_data_is_dropped(store, clock):
    store.apply(
        batch(
            principals=[user("s:a")],
            containers=[box("s:open", mode="members"), box("s:priv", "s:a"), box("s:team", "s:g")],
            members={"s:g": ["s:a"]},
        )
    )
    clock.now = NOW + timedelta(hours=1)
    assert sees(store, "s:a") == {"s:open", "s:priv", "s:team"}
    clock.now += timedelta(seconds=1)
    assert sees(store, "s:a") == {"s:open"}
    clock.now = NOW + timedelta(hours=24, seconds=1)
    assert sees(store, "s:a") == frozenset()


def test_old_member_list_is_dropped_even_if_the_container_was_just_read(store, clock):
    store.apply(
        batch(
            principals=[user("s:a")],
            containers=[box("s:1", "s:g")],
            members={"s:g": ["s:inner"], "s:inner": ["s:a"]},
        )
    )
    clock.now = later = NOW + timedelta(hours=2)
    store.apply(batch(later, containers=[box("s:1", "s:g", at=later)], members={"s:g": ["s:inner"]}))
    assert sees(store, "s:a") == frozenset()
    store.apply(batch(later, members={"s:inner": ["s:a"]}))
    assert sees(store, "s:a") == {"s:1"}


def test_time_in_the_future_does_not_extend_access(store, clock):
    future = NOW + timedelta(days=30)
    store.apply(batch(future, principals=[user("s:a")], containers=[box("s:1", "s:a", at=future)]))
    clock.now += timedelta(hours=2)
    assert sees(store, "s:a") == frozenset()


def test_recheck_uses_current_access_and_only_removes(store, clock):
    fill(store, items=[msg("s:1"), msg("s:2", "s:both"), msg("s:3", "s:hidden")])
    old = scope(store)
    assert store.recheck(old, ["s:1", "s:2", "s:3", "s:none"]) == {"s:1", "s:2"}
    store.apply(batch(containers=[box("s:both", "s:b"), box("s:hidden", "s:a")]))
    assert store.recheck(old, ["s:1", "s:2", "s:3"]) == {"s:1"}
    clock.now += timedelta(hours=2)
    assert store.recheck(old, ["s:1"]) == set()


def test_acl_version_changes_only_with_access(store):
    fill(store)
    first = scope(store).acl_version
    store.apply(batch(items=[msg("s:1")]))
    fill(store)
    assert scope(store).acl_version == first
    store.apply(batch(containers=[box("s:c", "s:a", "s:b")]))
    assert scope(store).acl_version > first


# --- order of observation ----------------------------------------------------------------------------


def test_older_data_never_grants_access(store):
    old = NOW - timedelta(minutes=5)
    store.apply(
        batch(
            principals=[user("s:a", active=False), user("s:b")],
            containers=[box("s:1"), box("s:2", "s:g")],
            members={"s:g": []},
        )
    )
    store.apply(
        batch(old, principals=[user("s:a")], members={"s:g": ["s:b"]}, containers=[box("s:1", "s:b", at=old)])
    )
    assert sees(store, "s:a") == sees(store, "s:b") == frozenset()
    # An old batch cannot carry a newer access list either.
    store.apply(batch(old, containers=[box("s:1", "s:b", at=NOW)]))
    assert sees(store, "s:b") == frozenset()


def test_older_data_never_restores_what_was_deleted(store):
    old, new = NOW - timedelta(minutes=5), NOW + timedelta(seconds=1)
    fill(store, items=[msg("s:1"), msg("s:2", "s:both")])
    store.apply(batch(deleted_items=["s:1"], deleted_containers=["s:both"]))
    store.apply(
        batch(
            old,
            containers=[box("s:both", "s:a", at=old)],
            items=[msg("s:1"), msg("s:2", "s:both"), msg("s:2", "s:c")],
        )
    )
    assert store.items(scope(store), ["s:1", "s:2"]) == {}
    assert "s:both" not in sees(store, "s:a")
    store.apply(
        batch(new, containers=[box("s:both", "s:a", at=new)], items=[msg("s:1"), msg("s:2", "s:both")])
    )
    assert set(store.items(scope(store), ["s:1", "s:2"])) <= {"s:1", "s:2"}


def test_older_item_does_not_undo_an_edit_or_a_move(store):
    fill(store, items=[msg("s:1", "s:hidden", "new")])
    store.apply(
        batch(
            NOW - timedelta(minutes=1),
            items=[msg("s:1", "s:c", "old")],
            links=[Link("s:1", "mentions", "s:a", "recorded", ("s:1",))],
        )
    )
    assert store.items(scope(store), ["s:1"]) == {}
    assert store.items(scope(store, "s:b"), ["s:1"])["s:1"].body == "new"
    assert store.links(scope(store, "s:b"), "s:1") == []


def test_late_deletion_still_deletes(store):
    """An event's own time can be just before the read that still saw the item."""
    fill(store, items=[msg("s:1")])
    store.apply(batch(NOW - timedelta(seconds=1), deleted_items=["s:1"]))
    assert store.items(scope(store), ["s:1"]) == {}


# --- content ----------------------------------------------------------------------------------------


def test_item_round_trip(store):
    item = msg(
        "s:1",
        title="T",
        kind="issue",
        author_id="s:a",
        url="http://x/1",
        thread_id="s:1",
        status="open",
        properties={"labels": ["b", "a"], "key": "X-1"},
        updated_at=NOW + timedelta(microseconds=123457),
    )
    fill(store, items=[item])
    assert store.items(scope(store), ["s:1", "s:none"]) == {"s:1": item}


def test_hidden_and_missing_look_the_same_in_every_read(store):
    fill(
        store,
        items=[msg("s:h", "s:hidden", url="http://h", thread_id="s:h")],
        changes=[Change("s:h", "status", "a", "b", NOW)],
        links=[Link("s:h", "assigned_to", "s:b", "recorded", ("s:h",))],
    )
    s, b = scope(store), scope(store, "s:b")
    assert (
        store.items(b, ["s:h"])
        and store.thread(b, "s:h")
        and store.links(b, "s:h")
        and store.changes(b, "s:h")
        and store.find(b, ["http://h"])
    )
    for id in ("s:h", "s:none"):
        assert store.items(s, [id]) == {}
        assert store.thread(s, id) == store.links(s, id) == store.changes(s, id) == []
        assert store.recheck(s, [id]) == set()
    assert store.find(s, ["http://h", "http://none"]) == {}
    assert store.chunks(s, range(100)) == {}
    assert len(store.chunks(b, range(100))) == 1


def test_item_in_an_unknown_container_is_stored_nowhere_and_reported(store, caplog):
    fill(store, items=[msg("s:1", body="first")])
    store.apply(
        batch(
            items=[msg("s:1", "s:unknown", "SECRET"), msg("s:2", "s:unknown", "SECRET")],
            changes=[Change("s:2", "title", "SECRET", None, NOW)],
            links=[Link("s:2", "mentions", "s:a", "recorded", ("s:2",))],
        )
    )
    assert store.rejected == ("s:1", "s:2")
    assert "s:2" in caplog.text
    assert "SECRET" not in caplog.text
    stored = {t: rows for t, rows in dump(store).items() if t != "tombstones"}
    assert "SECRET" not in repr(stored) and "s:2" not in repr(stored) and "first" not in repr(stored)
    store.apply(batch(containers=[box("s:unknown", "s:a")], items=[msg("s:2", "s:unknown")]))
    assert store.rejected == ()
    assert set(store.items(scope(store), ["s:2"])) == {"s:2"}


def test_moving_an_item_moves_chunks_index_and_history(store):
    fill(store, items=[msg("s:1")], changes=[Change("s:1", "status", "a", "b", NOW)])
    store.apply(batch(items=[msg("s:1", "s:hidden")]))
    a, b = scope(store), scope(store, "s:b")
    assert store.items(a, ["s:1"]) == {} and store.changes(a, "s:1") == []
    assert store.chunks(a, range(100)) == {}
    assert len(store.chunks(b, range(100))) == len(store.changes(b, "s:1")) == 1
    assert {row[0] for row in dump(store)["copy_chunks"]} == {"s:hidden"}


def test_deleting_removes_every_copy(store):
    fill(
        store,
        items=[msg("s:1", body="GONE"), msg("s:2", "s:both", "GONE"), msg("s:3")],
        changes=[Change("s:1", "title", "GONE", None, NOW)],
        links=[Link("s:3", "blocks", "s:1", "recorded", ("s:3",))],
    )
    store.apply(batch(deleted_items=["s:1"], deleted_containers=["s:both"]))
    rows = dump(store)
    for ids_only in ("tombstones", "incarnations"):
        rows.pop(ids_only)
    assert store.links(scope(store), "s:3") == []
    rows.pop("links")  # the link from s:3 stays, unseen, in case s:1 comes back
    assert "GONE" not in repr(rows) and "s:1" not in repr(rows) and "s:both" not in repr(rows)
    assert set(store.items(scope(store), ["s:1", "s:2", "s:3"])) == {"s:3"}


def test_chunk_ids_are_never_reused(store):
    fill(store, items=[msg("s:1")])
    [before] = store.chunks(scope(store), range(100))
    store.apply(batch(deleted_items=["s:1"]))
    store.apply(batch(items=[msg("s:2")]))
    assert before not in store.chunks(scope(store), range(100))


def test_index_is_refreshed_when_only_the_update_time_changes(store):
    fill(store, items=[msg("s:1")])
    store.apply(batch(items=[msg("s:1", updated_at=NOW + timedelta(days=1))]))
    [(_, _, updated_at, _, _)] = dump(store)["copy_chunks"]
    assert updated_at == (NOW + timedelta(days=1)).timestamp()


def prefixes(store):
    return sorted(row[3] for row in dump(store)["copy_chunks"])


def test_replies_follow_the_first_message_of_their_thread(store):
    reply = msg("s:2", body="yes", thread_id="s:1")
    fill(store, items=[reply])
    assert prefixes(store) == ["s:c"]
    store.apply(batch(items=[msg("s:1", body="refund?", thread_id="s:1")]))
    assert prefixes(store) == ["s:c", "s:c > refund?"]
    store.apply(batch(items=[msg("s:1", body="edited", thread_id="s:1")]))
    assert prefixes(store) == ["s:c", "s:c > edited"]
    store.apply(batch(items=[msg("s:1", "s:hidden", "edited", thread_id="s:1")]))
    assert prefixes(store) == ["s:c", "s:hidden"]
    store.apply(batch(items=[msg("s:1", body="back", thread_id="s:1")]))
    store.apply(batch(deleted_items=["s:1"]))
    assert prefixes(store) == ["s:c"]


def test_renaming_a_container_renames_it_in_its_messages(store):
    fill(store, items=[msg("s:1")])
    store.apply(batch(containers=[box("s:c", "s:a", name="new-name")]))
    assert prefixes(store) == ["new-name"]


def test_thread_shows_only_readable_items_in_order(store):
    def at(n):
        return {"thread_id": "s:1", "created_at": NOW + timedelta(minutes=n)}

    fill(
        store,
        items=[
            msg("s:4", **at(3)),
            msg("s:1", "s:hidden", **at(0)),
            msg("s:2", "s:both", **at(2)),
            msg("s:3", **at(1)),
        ],
    )
    assert [i.id for i in store.thread(scope(store), "s:1")] == ["s:3", "s:2", "s:4"]
    assert [i.id for i in store.thread(scope(store, "s:b"), "s:1")] == ["s:1", "s:2"]


# --- links -----------------------------------------------------------------------------------------


def test_link_needs_both_ends_and_all_evidence(store):
    good = Link("s:1", "blocks", "s:2", "recorded", ("s:1", "s:2"))
    fill(
        store,
        items=[msg("s:1"), msg("s:2"), msg("s:h", "s:hidden")],
        links=[
            good,
            Link("s:1", "mentions", "s:h", "recorded", ("s:1",)),
            Link("s:h", "mentions", "s:1", "recorded", ("s:1",)),
            Link("s:1", "duplicates", "s:2", "recorded", ("s:1", "s:h")),
            Link("s:1", "mentions", "s:none", "recorded", ("s:1",)),
            Link("s:1", "closes", "s:2", "recorded", ()),
        ],
    )
    assert store.links(scope(store), "s:1") == store.links(scope(store), "s:2") == [good]


def test_link_to_a_person_needs_them_in_readable_data(store):
    recorded = Link("s:1", "assigned_to", "s:b", "recorded", ("s:1",))
    guess = Link("s:1", "led_by", "s:b", "inferred", ("s:1",))
    fill(store, items=[msg("s:1"), msg("s:h", "s:hidden", author_id="s:b")], links=[guess])
    assert store.links(scope(store), "s:1") == []
    store.apply(batch(items=[msg("s:1")], links=[guess, recorded]))
    assert set(store.links(scope(store), "s:1")) == {recorded, guess}
    store.apply(batch(items=[msg("s:1"), msg("s:2", author_id="s:b")], links=[guess]))
    assert store.links(scope(store), "s:1") == [guess]


def test_source_links_are_replaced_with_their_evidence_item(store):
    def assigned(to):
        return Link("s:1", "assigned_to", to, "recorded", ("s:1",))

    fill(store, items=[msg("s:1")], links=[assigned("s:a")])
    store.apply(batch(items=[msg("s:1")], links=[assigned("s:b")]))
    assert store.links(scope(store), "s:1") == [assigned("s:b")]
    store.apply(batch(items=[msg("s:1")]))
    assert store.links(scope(store), "s:1") == []


def test_text_references_resolve_within_the_scope_even_if_the_target_arrives_later(store):
    fill(store, items=[msg("s:1", body="see @ENG-7 and @http://X/9")])
    assert store.links(scope(store), "s:1") == []
    store.apply(
        batch(items=[msg("s:7", properties={"key": "eng-7"}), msg("s:9", "s:hidden", url="http://x/9")])
    )
    link = Link("s:1", "mentions", "s:7", "stated", ("s:1",), "text")
    assert store.links(scope(store), "s:1") == store.links(scope(store), "s:7") == [link]
    assert store.links(scope(store, "s:b"), "s:9") == []
    store.apply(batch(items=[msg("s:1", body="never mind")]))
    assert store.links(scope(store), "s:7") == []


def test_find_ignores_case(store):
    fill(
        store,
        items=[
            msg("s:1", properties={"key": "ENG-7"}),
            msg("s:2", url="http://X/2"),
            msg("s:3", "s:hidden", properties={"key": "ENG-7"}),
        ],
    )
    assert store.find(scope(store), ["eng-7", "http://x/2", "nope"]) == {
        "eng-7": ["s:1"],
        "http://x/2": ["s:2"],
    }


# --- transactions -----------------------------------------------------------------------------------


def test_failed_batch_leaves_nothing_behind(store):
    fill(store, items=[msg("s:1")], cursor="1")
    before = dump(store)
    with pytest.raises(TypeError):
        store.apply(
            batch(
                cursor="2", items=[msg("s:2"), msg("s:3", properties={"x": object()})], deleted_items=["s:1"]
            )
        )
    assert dump(store) == before


def test_incarnation_rises_when_a_deleted_container_returns(tmp_path, clock):
    with SqliteStore(tmp_path / "x.db", clock=clock) as store:
        assert store.incarnation("s:c") is None
        fill(store)
        fill(store)
        first = store.incarnation("s:c")
        assert first is not None and store.incarnation("s:both") == first
        store.apply(batch(deleted_containers=["s:c"]))
        assert store.incarnation("s:c") is None
    with SqliteStore(tmp_path / "x.db", clock=clock) as store:
        fill(store)
        assert store.incarnation("s:c") > first
        assert store.incarnation("s:both") == first


def test_cursor_and_freshness(store):
    fill(store, cursor="1")
    store.apply(batch(source="g"))
    assert (store.cursor("s"), store.cursor("g"), store.cursor("?")) == ("1", None, None)
    assert store.freshness(scope(store)) == {}
    early = NOW - timedelta(hours=1)
    for source in ("s", "g"):
        store.record_sync(source, early)
    store.apply(batch(items=[msg("s:h", "s:hidden")]))
    assert store.freshness(scope(store)) == {"s": early}, "a hidden message must not move it"
    assert store.cursor("s") == "1"


def test_read_connection_is_read_only_and_holds_one_snapshot(store):
    fill(store)
    db = store.read()
    store.apply(batch(items=[msg("s:1")]))
    assert db.execute("SELECT count(*) FROM items").fetchone() == (0,)
    with pytest.raises(Exception, match="readonly"):
        db.execute("DELETE FROM items")
    db.close()


def test_reads_from_many_threads_during_writes(store):
    fill(store)

    def read(_):
        return len(store.items(scope(store), [f"s:{n}" for n in range(50)]))

    with ThreadPoolExecutor(8) as pool:
        reads = pool.map(read, range(200))
        for n in range(50):
            store.apply(batch(items=[msg(f"s:{n}")]))
        assert all(0 <= n <= 50 for n in reads)
    assert read(0) == 50


def test_state_survives_reopening(tmp_path, clock):
    with SqliteStore(tmp_path / "x.db", [], AdminRules(), clock=clock) as store:
        fill(store, items=[msg("s:1")])
        before = dump(store)
    with SqliteStore(tmp_path / "x.db", [], AdminRules(), clock=clock) as store:
        assert dump(store) == before


def test_admin_can_link_accounts(store):
    store.apply(batch(principals=[user("s:a"), user("g:a")], containers=[box("g:1", "g:a")]))
    person = store.person_of("s:a")
    store.link_person(person, "g:a")
    assert sees(store, "s:a") == {"g:1"}
    assert [p.principals for p in store.people()] == [{"s:a", "g:a"}]
    store.unlink_person(person, "g:a")
    assert sees(store, "s:a") == frozenset()
    new = store.add_person("Ben", "ben@co")
    store.link_person(new, "g:a")
    assert store.resolve_scope(Caller(store.person_for_email("ben@co"), ALL)).containers == {"g:1"}


# --- listings ---------------------------------------------------------------------------------------


def scanned(store, scan, at=NOW):
    day = timedelta(days=1)
    fill(
        store,
        items=[
            msg("s:root", thread_id="s:root"),
            msg("s:reply", thread_id="s:root"),
            msg("s:reply2", thread_id="s:root"),
            msg("s:single"),
            msg("s:old", created_at=NOW - day),
            msg("s:elsewhere", "s:both"),
        ],
    )
    store.apply(batch(at, scans=[scan]))
    return {row[0] for row in dump(store)["items"]}


EVERYTHING = {"s:root", "s:reply", "s:reply2", "s:single", "s:old", "s:elsewhere"}


@pytest.mark.parametrize(
    ("scan", "gone"),
    [
        (Scan("s:c", frozenset()), {"s:root", "s:single", "s:old"}),
        (Scan("s:c", frozenset({"s:root"}), after=NOW), {"s:single"}),
        (Scan("s:c", frozenset(), before=NOW), {"s:old"}),
        (Scan("s:c", frozenset({"s:root", "s:reply"}), thread_id="s:root"), {"s:reply2"}),
        (
            Scan("s:c", frozenset({"s:root"}), include_replies=True),
            {"s:reply", "s:reply2", "s:single", "s:old"},
        ),
    ],
)
def test_scan_deletes_what_a_complete_listing_lacks(store, scan, gone):
    assert scanned(store, scan) == EVERYTHING - gone


def test_scan_with_a_prefix_matches_it_literally(store):
    fill(store, items=[msg("s:a_1:1"), msg("s:a_1:2"), msg("s:aX1:3"), msg("s:A_1:4")])
    store.apply(batch(scans=[Scan("s:c", frozenset({"s:a_1:1"}), id_prefix="s:a_1:")]))
    assert {row[0] for row in dump(store)["items"]} == {"s:a_1:1", "s:aX1:3", "s:A_1:4"}


@pytest.mark.parametrize(
    ("scan", "kept_out"),
    [
        (Scan("s:c", frozenset({"s:listed"})), {"s:late"}),
        (Scan("s:c", frozenset({"s:listed"}), include_replies=True), {"s:late", "s:reply"}),
        (Scan("s:c", frozenset({"s:listed"}), after=NOW + timedelta(days=1)), set()),
        (Scan("s:c", frozenset({"s:listed"}), id_prefix="s:re", include_replies=True), {"s:reply"}),
        (Scan("s:c", frozenset({"s:late"}), thread_id="s:late"), {"s:reply"}),
    ],
)
def test_item_read_before_a_listing_that_lacked_it_stays_out(store, scan, kept_out):
    before = NOW - timedelta(seconds=5)
    items = [msg("s:late"), msg("s:listed"), msg("s:reply", thread_id="s:late"), msg("s:else", "s:both")]
    fill(store)
    store.apply(batch(scans=[scan]))
    store.apply(batch(before, items=items))
    assert {i.id for i in items} - {row[0] for row in dump(store)["items"]} == kept_out
    store.apply(batch(items=items))
    assert {row[0] for row in dump(store)["items"]} == {i.id for i in items}


def test_remembered_listings_do_not_pile_up(store, clock):
    fill(store)
    for day in range(5):
        clock.now = NOW + timedelta(days=2 * day)
        store.apply(batch(clock.now, scans=[Scan("s:c", frozenset({"s:x"}), before=clock.now)]))
    rows = dump(store)
    assert len(rows["scans"]) == len(rows["scan_awaited"]) == 1


def test_scan_older_than_an_item_does_not_delete_it(store):
    assert scanned(store, Scan("s:c", frozenset()), NOW - timedelta(seconds=1)) == EVERYTHING


def test_full_container_list_deletes_the_others_of_that_source(store):
    fill(store, items=[msg("s:1"), msg("s:2", "s:both")])
    store.apply(batch(source="g", containers=[box("g:1", "s:a")]))
    store.apply(batch(NOW - timedelta(seconds=1), all_containers=frozenset()))
    assert sees(store, "s:a") == {"s:c", "s:both", "g:1"}
    store.apply(batch(all_containers=frozenset({"s:c"})))
    assert sees(store, "s:a") == {"s:c", "g:1"}
    assert set(store.items(scope(store), ["s:1", "s:2"])) == {"s:1"}


# --- names and staleness ----------------------------------------------------------------------------


def test_names_only_for_people_on_readable_items(store):
    people = ("author", "lead", "owner", "actor", "linked", "hidden", "absent")
    fill(
        store,
        items=[
            msg("s:1", author_id="s:author", properties={"lead": "s:lead", "code_owners": ["s:owner"]}),
            msg("s:h", "s:hidden", author_id="s:hidden"),
        ],
        changes=[Change("s:1", "status", None, "x", NOW, "s:actor")],
        links=[
            Link("s:1", "assigned_to", "s:linked", "recorded", ("s:1",)),
            Link("s:1", "assigned_to", "s:absent", "recorded", ("s:1", "s:h")),
        ],
    )
    store.apply(batch(principals=[user(f"s:{p}") for p in people]))
    found = store.names(scope(store), [f"s:{p}" for p in people] + ["s:nobody"])
    assert found == {f"s:{p}": f"s:{p}" for p in people[:5]}


def test_container_names(store):
    fill(store)
    assert store.container_names(scope(store)) == {"s:c": "s:c", "s:both": "s:both"}


def test_every_read_hides_containers_whose_access_data_got_old(store, clock):
    fill(
        store,
        items=[msg("s:1", author_id="s:a", url="http://1", body="@http://2"), msg("s:2", url="http://2")],
        changes=[Change("s:1", "status", "a", "b", NOW)],
        links=[Link("s:1", "assigned_to", "s:a", "recorded", ("s:1",))],
    )
    store.record_sync("s", NOW)
    held = scope(store)

    def read_everything():
        return [
            store.items(held, ["s:1"]),
            store.chunks(held, range(9)),
            store.thread(held, "s:1"),
            store.links(held, "s:1"),
            store.changes(held, "s:1"),
            store.find(held, ["http://1"]),
            store.names(held, ["s:a"]),
            store.container_names(held),
            store.freshness(held),
        ]

    assert all(read_everything())
    clock.now += timedelta(hours=2)
    assert not any(read_everything())


def test_urls_attached_by_the_source_are_recorded_references(store):
    fill(store, items=[msg("s:1", body="see @http://2"), msg("s:2", url="http://2")])
    assert [link.basis for link in store.links(scope(store), "s:1")] == ["stated"]
    store.apply(batch(items=[msg("s:1", body="see @http://2", properties={"linked_urls": ["http://2"]})]))
    assert [link.basis for link in store.links(scope(store), "s:2")] == ["recorded"]


# --- found in review -------------------------------------------------------------------------------


def test_old_user_list_stops_counting(store, clock):
    store.apply(batch(principals=[user("s:a")]))
    clock.now = later = NOW + timedelta(hours=25)
    store.apply(batch(later, containers=[box("s:1", mode="members", at=later), box("s:2", "s:a", at=later)]))
    assert sees(store, "s:a") == frozenset()
    store.apply(batch(later, principals=[user("s:a")]))
    assert sees(store, "s:a") == {"s:1", "s:2"}


def test_broken_text_and_early_dates_do_not_block_a_batch(store):
    early = datetime(1901, 2, 3, 4, 5, 6, 789, tzinfo=UTC)
    odd = msg("s:1", body="a\ud800b", title="\udfff", created_at=early, properties={"labels": ["\ud800"]})
    fill(store, items=[odd, msg("s:2")], changes=[Change("s:1", "title", "\ud800", "x", early)])
    items = store.items(scope(store), ["s:1", "s:2"])
    assert items["s:1"].body == "a\ufffdb"
    assert items["s:1"].created_at == early
    assert items["s:1"].properties == {"labels": ["\ufffd"]}
    assert "s:2" in items
    assert store.changes(scope(store), "s:1")[0].at == early


def test_fresh_link_survives_an_outdated_copy_of_its_other_end(store):
    old = NOW - timedelta(minutes=5)
    link = Link("s:pr", "closes", "s:1", "recorded", ("s:pr",))
    fill(store, items=[msg("s:1")])
    store.apply(batch(old, items=[msg("s:pr"), msg("s:1", body="older")], links=[link]))
    assert store.links(scope(store), "s:pr") == [link]


def test_link_returns_with_the_container_of_its_other_end(store):
    link = Link("s:pr", "closes", "s:1", "recorded", ("s:pr",))
    fill(store, items=[msg("s:pr"), msg("s:1", "s:both")], links=[link])
    store.apply(batch(deleted_containers=["s:both"]))
    assert store.links(scope(store), "s:pr") == []
    fill(store)
    store.apply(batch(items=[msg("s:1", "s:both")]))
    assert store.links(scope(store), "s:pr") == [link]


def test_references_are_extracted_again_when_the_key_changes(tmp_path, clock):
    def by_repo(item):
        key = item.properties.get("key", "")
        return [Ref("mentions", key.split("#")[0] + "#2")] if "#2" in item.body else []

    with SqliteStore(tmp_path / "x.db", extract_refs=by_repo, clock=clock) as store:
        for repo in ("o/old", "o/new"):
            fill(
                store,
                items=[
                    msg("s:1", body="see #2", properties={"key": f"{repo}#1"}),
                    msg("s:2", properties={"key": f"{repo}#2"}),
                ],
            )
            assert [link.dst for link in store.links(scope(store), "s:1")] == ["s:2"]


def test_rejected_item_is_accepted_from_older_data_only_in_the_container_it_moved_to(store):
    old = NOW - timedelta(minutes=5)
    fill(store)
    store.apply(batch(items=[msg("s:1", "s:new")]))
    store.apply(batch(old, items=[msg("s:1", "s:c")]))
    assert store.items(scope(store), ["s:1"]) == {}, "it had already left s:c"
    store.apply(batch(old, containers=[box("s:new", "s:a", at=old)], items=[msg("s:1", "s:new")]))
    assert set(store.items(scope(store), ["s:1"])) == {"s:1"}


# --- forgetting ------------------------------------------------------------------------------------


def files(store_path):
    for _ in range(100):
        try:
            return b"".join(p.read_bytes() for p in store_path.parent.glob(store_path.name + "*"))
        except (PermissionError, FileNotFoundError):    # SQLite holds a lock on Windows, or removed the log
            time.sleep(0.05)
    raise AssertionError("the database files stayed locked")


def test_forgetting_a_source_leaves_nothing_of_it_in_the_files(tmp_path, clock):
    path = tmp_path / "x.db"
    canary = "CANARYTEXT"
    email = {"email": "a@co", "email_verified": True}
    with SqliteStore(path, [CopyIndex()], AdminRules(), words_as_refs, clock=clock) as store:
        fill(store, items=[msg("s:1")])
        store.apply(batch(principals=[user("s:a", **email)]))
        kept = dump(store)
        store.apply(
            batch(
                source="g",
                cursor=canary,
                principals=[user("g:a", **email), group("g:t")],
                containers=[box("g:1", "g:a", "g:t", name=canary)],
                members={"g:t": ["g:a"]},
                items=[msg(f"g:{n}", "g:1", f"{canary} @x " * 300, author_id="g:a") for n in range(20)],
                changes=[Change("g:1", "title", canary, None, NOW)],
                deleted_items=["g:old"],
                scans=[Scan("g:1", frozenset({"g:x"}))],
            )
        )
        store.apply(batch(items=[msg("s:2")], links=[Link("s:2", "blocks", "g:1", "recorded", ("s:2",))]))
        store.record_sync("g", NOW)
        assert canary.encode() in files(path)
        assert sees(store, "s:a") == {"s:c", "s:both", "g:1"}

        store.forget_source("g")
        assert canary.encode() not in files(path)
        rows = dump(store)
        assert rows.pop("person_aliases") == [("person:g:a", "s:a")]  # an id issued earlier keeps working
        assert "g:" not in repr(rows)
        assert sees(store, "s:a") == {"s:c", "s:both"}
        assert store.cursor("g") is None
        store.apply(batch(deleted_items=["s:2"]))
        left = dump(store)
        for table in ("acl_version", "tombstones", "person_aliases"):
            left.pop(table), kept.pop(table)
        assert left == kept
        old = NOW - timedelta(days=1)
        store.apply(batch(old, source="g", containers=[box("g:1", at=old)], items=[msg("g:1", "g:1")]))
        assert store.rejected == () and store.incarnation("g:1") == 1


def test_person_named_after_a_forgotten_account_keeps_their_other_accounts(store):
    email = {"email": "a@co", "email_verified": True}
    store.apply(batch(source="g", principals=[user("g:a", **email), user("g:b")]))
    store.apply(batch(principals=[user("s:a", **email)], containers=[box("s:1", "s:a")]))
    person, other = store.person_of("s:a"), store.person_of("g:b")
    assert person == "person:g:a"
    store.forget_source("g")
    assert store.resolve_scope(Caller(person, ALL)).containers == {"s:1"}
    assert store.resolve_scope(Caller(other, ALL)).containers == frozenset()


@pytest.mark.parametrize("elsewhere", [False, True])
def test_forgetting_clears_the_file_even_if_readers_have_it_mapped(tmp_path, clock, elsewhere):
    path = tmp_path / "x.db"
    with SqliteStore(path, clock=clock) as store, SqliteStore(path, clock=clock) as other_process:
        fill(store, items=[msg(f"s:{n}", body="CANARYTEXT " * 300) for n in range(500)])
        store._empty_log()
        size = path.stat().st_size
        assert len(store.items(scope(store), [f"s:{n}" for n in range(500)])) == 500
        if elsewhere:
            assert len(other_process.items(scope(store), [f"s:{n}" for n in range(500)])) == 500
        store.forget_source("s")
        assert b"CANARYTEXT" not in files(path)
        assert elsewhere or path.stat().st_size < size / 2


def test_forgetting_reports_a_full_disk_after_deleting(store, monkeypatch):
    fill(store, items=[msg("s:1")])
    monkeypatch.setattr("indexer.store.disk_free", lambda path: 10)
    with pytest.raises(OSError, match="disk space"):
        store.forget_source("s")
    assert dump(store)["items"] == dump(store)["copy_chunks"] == []


def test_our_own_accounts_cannot_be_forgotten(store):
    with pytest.raises(ValueError):
        store.forget_source("indexer")


def test_ordinary_deletion_overwrites_the_text(tmp_path, clock):
    path = tmp_path / "x.db"
    with SqliteStore(path, clock=clock) as store:
        fill(store, items=[msg(f"s:{n}", body="CANARYTEXT " * 500) for n in range(20)])
        store.apply(batch(deleted_items=[f"s:{n}" for n in range(20)]))
    assert b"CANARYTEXT" not in files(path)


# --- batched reads -------------------------------------------------------------------------------


def test_links_among_is_links_for_many_items_and_some_relations(store):
    ends = ["s:1", "s:2", "s:3", "s:h", "s:a", "s:b", "s:none"]
    links = [
        Link(src, rel, dst, basis, evidence)
        for src in ends[:4]
        for dst in ends
        for rel, basis, evidence in (
            ("blocks", "recorded", (src,)),
            ("assigned_to", "inferred", (src,)),
            ("closes", "recorded", (src, "s:h")),
        )
        if src != dst
    ]
    fill(store, links=links, items=[
        msg("s:1", body="@k2 @kh", author_id="s:a"), msg("s:2", "s:both", "@k1", properties={"key": "k2"}),
        msg("s:3", properties={"key": "k1"}), msg("s:h", "s:hidden", "@k2", properties={"key": "kh"})])
    ids = ["s:1", "s:2", "s:h", "s:none", "s:1"]
    for person in ("s:a", "s:b"):
        view = scope(store, person)
        for rels in ({"mentions"}, {"blocks", "assigned_to"}, {"closes", "mentions"}, set()):
            expected = {link for id in ids for link in store.links(view, id) if link.rel in rels}
            found = store.links_among(view, ids, rels)
            assert len(found) == len(set(found)), "each link once"
            assert set(found) == expected
    assert store.links_among(scope(store), ["s:1"], {"mentions", "blocks"})
    assert store.links_among(scope(store), [], {"mentions"}) == []


def test_with_replies_counts_only_other_readable_items(store):
    def reply(id, root, container="s:c"):
        return msg(id, container, thread_id=root)

    fill(store, items=[
        reply("s:1", "s:1"), reply("s:1a", "s:1"),
        reply("s:2", "s:2"), reply("s:2a", "s:2", "s:hidden"),
        reply("s:3", "s:3"), msg("s:4"),
        reply("s:5", "s:5", "s:hidden"), reply("s:5a", "s:5")])  # fmt: skip
    ids = ["s:1", "s:1a", "s:2", "s:3", "s:4", "s:5", "s:none"]
    assert store.with_replies(scope(store), ids) == {"s:1"}
    assert store.with_replies(scope(store, "s:b"), ids) == set()


def test_account_not_listed_for_a_day_reads_nothing_however_it_is_named(store, clock):
    people = [user("s:direct"), user("s:grouped"), user("s:member"), user("g:linked")]
    store.apply(batch(principals=people))
    added = store.add_person("Asha", "asha@co")
    store.link_person(added, "g:linked")

    def lists_without_accounts(at):
        """The list of accounts fails, everything else is read as usual."""
        clock.now = at
        store.apply(batch(at, members={"s:g": ["s:grouped"]}, containers=[
            box("s:1", "s:direct", at=at), box("s:2", "s:g", at=at), box("s:3", at=at, mode="members"),
            box("s:4", "s:g", at=at, mode="members"), box("g:1", "g:linked", at=at),
            box("s:own", added.removeprefix("person:"), at=at)]))  # fmt: skip

    def all_seen():
        seen = {p.id: sees(store, p.id) for p in people}
        return seen | {"added": store.resolve_scope(Caller(added, ALL)).containers}

    lists_without_accounts(NOW)
    start = all_seen()
    assert start["s:direct"] == {"s:1", "s:3", "s:4"} and start["s:grouped"] == {"s:2", "s:3", "s:4"}
    assert start["added"] == {"g:1", "s:own"}
    for hours in (1, 5, 12, 24):
        lists_without_accounts(NOW + timedelta(hours=hours))
        assert all_seen() == start, "a short failure hides nothing"
    lists_without_accounts(NOW + timedelta(hours=24, seconds=1))
    nothing = dict.fromkeys(start, frozenset())
    # The administrator vouches for this account and no source ever lists it.
    assert all_seen() == nothing | {"added": {"s:own"}, "g:linked": {"s:own"}}
    store.apply(batch(clock.now, principals=people))
    assert all_seen() == start


# --- long work ------------------------------------------------------------------------------------


def test_many_thread_scans_of_a_big_channel_are_quick(store):
    fill(store)
    for start in range(0, 20_000, 5000):
        store.apply(batch(items=[
            msg(f"s:{n}", thread_id=f"s:{n - n % 2}") for n in range(start, start + 5000)]))  # fmt: skip
    threads = [Scan("s:c", frozenset({f"s:{n}"}), thread_id=f"s:{n}") for n in range(0, 200, 2)]
    prefixes = [Scan("s:c", frozenset(), id_prefix=f"s:1999{n}", include_replies=True) for n in range(5)]
    windows = [Scan("s:c", frozenset(), after=NOW + timedelta(minutes=n)) for n in range(1, 100)]
    started = time.process_time()
    store.apply(batch(scans=threads + prefixes + windows))
    assert time.process_time() - started < 1
    assert len(dump(store)["items"]) == 20_000 - 100 - 5


def test_reply_threads_reads_only_an_index(store):
    statements = []
    with store._snapshot() as db:
        db.set_trace_callback(statements.append)
    store.reply_threads("s:c")
    [query] = [sql for sql in statements if "FROM items" in sql]
    with store._snapshot() as db:
        db.set_trace_callback(None)
        plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query))
    assert "COVERING INDEX" in plan


def test_renaming_a_big_channel_does_not_hold_the_lock(store, monkeypatch):
    fill(store, items=[msg(f"s:{n}") for n in range(1200)])
    waits = []
    monkeypatch.setattr("indexer.store.pause", lambda: waits.append(prefixes(store).count("new")))
    store.apply(batch(containers=[box("s:c", "s:a", name="new")]))
    assert waits == [500, 1000, 1200], "others can write between small steps"
    assert set(prefixes(store)) == {"new"}


def test_interrupted_rename_is_finished_when_the_store_opens(tmp_path, clock, monkeypatch):
    class Crash(Exception):
        pass

    def crash():
        raise Crash

    with SqliteStore(tmp_path / "x.db", [CopyIndex()], clock=clock) as store:
        fill(store, items=[msg(f"s:{n}") for n in range(1200)])
        with monkeypatch.context() as patch, pytest.raises(Crash):
            patch.setattr("indexer.store.pause", crash)
            store.apply(batch(containers=[box("s:c", "s:a", name="new")]))
        assert set(prefixes(store)) == {"s:c", "new"}
    with SqliteStore(tmp_path / "x.db", [CopyIndex()], clock=clock) as store:
        assert set(prefixes(store)) == {"new"}


def test_access_health_counts_unusable_containers_per_source(store, clock):
    clock.now = NOW + timedelta(hours=2)
    store.apply(batch(clock.now, containers=[
        box("s:1", at=clock.now), box("s:old", at=NOW), box("s:open", at=NOW, mode="members"),
        box("s:bad", at=NOW, complete=False)]))  # fmt: skip
    store.apply(batch(clock.now, source="g", containers=[box("g:1", at=clock.now)]))
    assert store.access_health() == {"s": AccessHealth(4, 1, 1), "g": AccessHealth(1, 0, 0)}


# --- reviewer's attacks ---------------------------------------------------------------------------


ASHA = {"email": "asha@co", "email_verified": True}


def test_unlinked_accounts_stay_apart_after_disconnect_and_reconnect(store):
    def slack(at):
        store.apply(batch(at, principals=[user("s:1", **ASHA)], containers=[box("s:priv", "s:1", at=at)]))

    store.apply(batch(source="l", principals=[user("l:1", **ASHA)], containers=[box("l:t", "l:1")]))
    slack(NOW)
    assert sees(store, "l:1") == {"s:priv", "l:t"}
    store.unlink_person(store.person_of("l:1"), "s:1")
    store.forget_source("s")
    slack(NOW)
    assert sees(store, "l:1") == {"l:t"}


def test_email_blocked_by_a_deactivated_account_stays_blocked_after_forgetting(tmp_path, clock):
    path = tmp_path / "x.db"
    with SqliteStore(path, clock=clock) as store:
        store.apply(batch(principals=[user("s:1", active=False, **ASHA)]))
        store.apply(batch(source="l", principals=[user("l:1", **ASHA)], containers=[box("l:t", "l:1")]))
        store.forget_source("s")
        store.forget_source("l")
        assert b"asha@co" not in files(path)
    with SqliteStore(path, clock=clock) as store:
        store.apply(batch(source="l", principals=[user("l:1", **ASHA)], containers=[box("l:t", "l:1")]))
        store.apply(batch(source="g", principals=[user("g:1", **ASHA)]))
        assert sees(store, "g:1") == frozenset()


def excluding(path, clock, *ids):
    return SqliteStore(path, [CopyIndex()], AdminRules(excluded_containers=frozenset(ids)), clock=clock)


def derived(id, *parents, formerly=None):
    return replace(box(id, "s:a"), parents=frozenset(parents), formerly=formerly)


def test_container_is_excluded_when_all_its_parents_are(tmp_path, clock):
    path = tmp_path / "x.db"
    with SqliteStore(path, clock=clock) as store:
        store.apply(batch(principals=[user("s:a")], containers=[
            box("s:legal", "s:a"), box("s:hr", "s:a"), box("s:open", "s:a"), derived("s:one", "s:legal"),
            derived("s:both", "s:legal", "s:hr"), derived("s:mixed", "s:legal", "s:open"),
            derived("s:deep", "s:one", "s:both"), derived("s:deepmixed", "s:one", "s:mixed"),
            derived("s:unknown", "s:never-stored"), derived("s:self", "s:self", "s:legal"),
            derived("s:loop1", "s:loop2"), derived("s:loop2", "s:loop1"),
            derived("s:exit1", "s:exit2"), derived("s:exit2", "s:exit1", "s:legal")]))  # fmt: skip
        everything = sees(store, "s:a")
    with excluding(path, clock, "s:legal", "s:hr") as store:  # at once, without another sync
        gone = {"s:legal", "s:hr", "s:one", "s:both", "s:deep", "s:self", "s:exit1", "s:exit2"}
        assert sees(store, "s:a") == everything - gone
        store.apply(batch(deleted_containers=["s:one", "s:legal"]))
        assert "s:deep" not in sees(store, "s:a"), "also after what lies between was deleted"
        view = scope(store)
        store.apply(batch(containers=[derived("s:mixed", "s:legal")], items=[msg("s:m", "s:mixed")]))
        assert "s:mixed" not in sees(store, "s:a"), "the open parent left"
        assert store.recheck(view, ["s:m"]) == set()
        store.apply(batch(containers=[derived("s:both", "s:open")]))
        assert "s:both" in sees(store, "s:a")


def test_exclusion_follows_a_container_whose_id_changes(tmp_path, clock):
    path = tmp_path / "x.db"
    with excluding(path, clock, "s:1") as store:
        store.apply(batch(principals=[user("s:a")], containers=[box("s:1", "s:a"), box("s:x", "s:a")]))
        store.apply(batch(deleted_containers=["s:1"], containers=[derived("s:2", formerly="s:1")]))
        store.apply(batch(deleted_containers=["s:2"], containers=[derived("s:3", formerly="s:2")]))
        store.apply(batch(containers=[box("s:3", "s:a"), derived("s:child", "s:3")]))
        assert sees(store, "s:a") == {"s:x"}, "later syncs no longer mention the old id"
        store.apply(batch(deleted_containers=["s:3"]))
        store.apply(batch(containers=[box("s:3", "s:a")]))
        assert sees(store, "s:a") == {"s:x"}
        store.forget_source("s")
        store.apply(batch(principals=[user("s:a")], containers=[box("s:3", "s:a"), box("s:x", "s:a")]))
        assert sees(store, "s:a") == {"s:x"}


def test_old_batch_still_teaches_the_former_id(tmp_path, clock):
    with excluding(tmp_path / "x.db", clock, "s:1") as store:
        store.apply(batch(principals=[user("s:a")], containers=[box("s:2", "s:a")]))
        old = NOW - timedelta(minutes=1)
        store.apply(batch(old, containers=[derived("s:2", formerly="s:1")]))
        assert sees(store, "s:a") == frozenset()


@pytest.mark.parametrize("read", ["items", "thread", "chunks", "links", "links_among"])
def test_big_hidden_item_answers_as_fast_as_a_missing_one(store, read):
    big = "word " * 400_000
    fill(store, items=[msg("s:big", "s:hidden", big, properties={"key": "BIG"}), msg("s:1", body="@big")])
    with store.read() as db:
        chunk_ids = [id for (id,) in db.execute("SELECT id FROM chunks WHERE item_id = 's:big'")]
    view = scope(store)
    calls = {
        "items": lambda id: store.items(view, [id]),
        "thread": lambda id: store.thread(view, id),
        "links": lambda id: store.links(view, id),
        "links_among": lambda id: store.links_among(view, [id], {"mentions"}),
        "chunks": lambda id: store.chunks(view, chunk_ids[:1] if id == "s:big" else [10**9]),
    }

    def measure(id):
        started = time.perf_counter()
        assert not calls[read](id)
        return time.perf_counter() - started

    pairs = [(measure("s:big"), measure("s:none")) for _ in range(150)]
    big_time, none_time = (statistics.median(times) for times in zip(*pairs, strict=True))
    assert big_time < none_time * 1.5 + 0.0001


def eventually(check):
    deadline = time.monotonic() + 10
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    return check()


def test_deleted_text_leaves_the_log_file_soon(tmp_path, clock, monkeypatch):
    monkeypatch.setattr("indexer.store.LOG_LIFETIME", 0.2)
    path = tmp_path / "x.db"
    with SqliteStore(path, [CopyIndex()], clock=clock) as store:
        fill(store, items=[msg("s:1", body="CANARYTEXT"), msg("s:2", body="CANARYTEXT")])
        reader = store.read()
        store.apply(batch(deleted_items=["s:1"], items=[msg("s:2", body="edited")]))
        time.sleep(0.5)
        assert b"CANARYTEXT" in files(path), "a running search still needs the old text"
        store.apply(batch(items=[msg("s:3")]))  # and does not make the sync fail or wait
        reader.close()
        assert eventually(lambda: b"CANARYTEXT" not in files(path))


def test_log_is_emptied_at_most_once_per_interval_and_not_after_close(tmp_path, clock, monkeypatch):
    path = tmp_path / "x.db"
    store = SqliteStore(path, clock=clock)
    before = threading.active_count()
    for n in range(20):
        store.apply(batch(principals=[user(f"s:{n}")]))
    assert threading.active_count() <= before + 1
    store.close()
    assert eventually(lambda: threading.active_count() < before + 1)


def test_text_left_in_the_log_by_a_crash_is_cleared_after_the_next_start(tmp_path, clock, monkeypatch):
    monkeypatch.setattr("indexer.store.LOG_LIFETIME", 0.2)
    path = tmp_path / "x.db"
    holder = SqliteStore(path, clock=clock)._open_reader()  # keeps the log file when the store is dropped
    log = tmp_path / "x.db-wal"
    try:
        with SqliteStore(path, clock=clock):
            assert eventually(lambda: log.stat().st_size == 0)
    finally:
        holder.close()


# --- randomised ------------------------------------------------------------------------------------

SOURCES = ("s", "g", "l")


class Company:
    """Random batches, and the expected answers written from the rules rather than from the store."""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.now = NOW
        self.users, self.groups, self.containers, self.items = {}, {}, {}, {}
        self.people = range(5)
        self.users_seen = {}
        self.group_ids = [f"{s}:g{n}" for s in SOURCES for n in range(4)]
        self.container_ids = [f"{s}:c{n}" for s in SOURCES for n in range(4)]
        self.item_ids = [f"{s}:i{n}" for s in SOURCES for n in range(8)]

    def start(self):
        """Even people are joined by email and stay active; odd ones are linked by an administrator."""
        for person in self.people:
            for source in SOURCES:
                email = {"email": f"p{person}@co", "email_verified": True} if person % 2 == 0 else {}
                self.users[f"{source}:u{person}"] = user(f"{source}:u{person}", **email)
        self.users_seen = dict.fromkeys(self.users, self.now)
        return batch(self.now, principals=list(self.users.values()))

    def principals(self, source):
        ids = [f"{source}:u{p}" for p in self.people] + [g for g in self.group_ids if g[0] == source]
        return self.rng.sample(ids, self.rng.randrange(4))

    def next_batch(self):
        rng = self.rng
        self.now += timedelta(minutes=rng.choice([0, 1, 10, 40, 300]))
        b = batch(self.now, rng.choice(SOURCES))
        for _ in range(rng.randrange(4)):
            old = self.users[rng.choice(list(self.users))]
            odd = int(old.id[-1]) % 2
            new = replace(old, is_member=rng.random() < 0.7, active=not odd or rng.random() < 0.7)
            self.users[old.id] = new
            b.principals.append(new)
        if rng.random() < 0.08:
            b.principals = list(self.users.values())
        self.users_seen |= {p.id: self.now for p in b.principals}
        for g in rng.sample(self.group_ids, rng.randrange(6)):
            b.members[g] = None if rng.random() < 0.15 else self.principals(g[0])
            self.groups[g] = (b.members[g], self.now)
        b.deleted_containers = rng.sample(self.container_ids, rng.choice([0, 0, 0, 1]))
        b.deleted_items = rng.sample(self.item_ids, rng.choice([0, 0, 1]))
        for c in b.deleted_containers:
            self.containers.pop(c, None)
            self.items = {k: i for k, i in self.items.items() if i.container_id != c}
        for i in b.deleted_items:
            self.items.pop(i, None)
        for c in rng.sample(self.container_ids, rng.randrange(6)):
            container = box(
                c,
                *self.principals(c[0]),
                mode=rng.choice(["members", "restricted"]),
                at=self.now,
                complete=rng.random() < 0.85,
                name=f"{c}-{rng.randrange(2)}",
            )
            self.containers[c] = container
            b.containers.append(container)
        for i in rng.sample(self.item_ids, rng.randrange(8)):
            thread = rng.choice([None, i, f"{i[0]}:i0"])
            item = msg(
                i,
                f"{i[0]}:c{rng.randrange(4)}",
                rng.choice(["one", "two", "x " * 1600]),
                kind=rng.choice(["message", "issue"]),
                title=rng.choice(["", "T"]),
                thread_id=thread,
            )
            self.items.pop(i, None)
            if item.container_id in self.containers:
                self.items[i] = item
            b.items.append(item)
        return b

    def reaches(self, principal, accounts, limit, path=()):
        if principal in accounts:
            return True
        members, seen_at = self.groups.get(principal, (None, None))
        if members is None or principal in path or self.now - seen_at > limit:
            return False
        return any(self.reaches(m, accounts, limit, (*path, principal)) for m in members)

    def readable(self, person, caller, admin):
        accounts = {
            u.id
            for u in self.users.values()
            if u.id.endswith(f"u{person}") and u.active
            if self.now - self.users_seen[u.id] <= timedelta(hours=24)
        }
        answer = set()
        for c in self.containers.values():
            limit = timedelta(hours=1 if c.acl.mode == "restricted" else 24)
            if not c.acl.complete or self.now - c.acl.observed_at > limit:
                continue
            own = f"{c.source}:u{person}"
            as_member = c.acl.mode == "members" and own in accounts and self.users[own].is_member
            if not as_member and not any(self.reaches(p, accounts, limit) for p in c.acl.principals):
                continue
            grant = caller.grant
            if c.acl.mode == "restricted" and not grant.private and c.id not in grant.containers:
                continue
            if grant.sources is not None and c.source not in grant.sources:
                continue
            if caller.session_sources is not None and c.source not in caller.session_sources:
                continue
            if c.id in admin.excluded_containers or c.source in admin.excluded_sources:
                continue
            answer.add(c.id)
        return answer

    def caller(self, person_id):
        def some_sources():
            return self.rng.choice([None, None, frozenset(self.rng.sample(SOURCES, 2))])

        named = frozenset(self.rng.sample(self.container_ids, 3))
        return Caller(person_id, Grant(some_sources(), self.rng.random() < 0.5, named), some_sources())


@pytest.mark.parametrize("seed", range(12))
def test_random_companies_match_the_separate_answer(tmp_path, clock, seed):
    company = Company(seed)
    admin = AdminRules(frozenset(), frozenset({"g:c0"}))
    nonempty = 0
    with SqliteStore(tmp_path / "x.db", [CopyIndex()], admin, clock=clock) as store:
        store.apply(company.start())
        for person in company.people:
            if person % 2:
                store.link_person(store.person_of(f"s:u{person}"), f"g:u{person}")
                store.link_person(store.person_of(f"g:u{person}"), f"l:u{person}")
        for _ in range(15):
            b = company.next_batch()
            clock.now = company.now
            store.apply(b)
            after = dump(store)
            store.apply(b)
            again = dump(store)
            if {c.id for c in b.containers} & set(b.deleted_containers):
                # Deleting and re-adding a container is a real change each time, so its counters move.
                for counter in ("acl_version", "incarnations"):
                    again[counter] = after[counter]
            assert again == after, "applying twice changed something"
            for person in company.people:
                for caller in (
                    Caller(store.person_of(f"s:u{person}"), ALL),
                    company.caller(store.person_of(f"l:u{person}")),
                ):
                    expected = company.readable(person, caller, admin)
                    scope = store.resolve_scope(caller)
                    assert scope.containers == expected
                    nonempty += bool(expected)
                    items = {k: i for k, i in company.items.items() if i.container_id in expected}
                    assert store.items(scope, company.item_ids) == items
                    everything = Scope(caller, frozenset(company.container_ids), 0)
                    assert store.recheck(everything, company.item_ids) == set(items)
        assert nonempty > 20, "the comparison must not pass because everyone sees nothing"

        # However it got here, stored text must equal a store built once from the final state.
        with SqliteStore(tmp_path / "fresh.db", [CopyIndex()], admin, clock=clock) as fresh:
            fresh.apply(
                batch(
                    company.now,
                    containers=list(company.containers.values()),
                    items=list(company.items.values()),
                )
            )
            old, new = dump(store), dump(fresh)
            for table in ("chunks", "copy_chunks"):
                assert old[table] == new[table]
