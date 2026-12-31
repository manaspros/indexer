"""How much work one search does, counted in SQL statements and characters, never in seconds."""
import json
import sqlite3
from datetime import UTC, datetime

import pytest

from indexer import tools as tools_module
from indexer.lexical import ScopedBM25
from indexer.models import Acl, Caller, Container, Grant, Item, Principal, SyncBatch
from indexer.rank import SearchPipeline
from indexer.sql import joined
from indexer.store import SqliteStore
from indexer.tools import ContextTools, Session, clean

NOW = datetime.now(UTC)


class Work:
    """What SQLite was asked on any connection opened during the test, and the rows it handed over."""
    statements = rows = 0

    def statement(self, _):
        self.statements += 1

    def row(self, _, row):
        self.rows += 1
        return row


@pytest.fixture
def work(monkeypatch):
    work = Work()
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(work.statement)
        db.row_factory = work.row
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    return work


def search(path, work, containers):
    """One search by someone who can open every container. Each holds one document, and 30 of them match."""
    boxes = [Container(f"slack:channel:{i}", "slack", "channel", f"c{i}",
                       Acl("restricted", frozenset({"slack:user:1"}), NOW)) for i in range(containers)]
    items = [Item(f"slack:msg:{i}", "slack", box.id, "message", "", "retry later" if i < 30 else "later", NOW,
                  NOW, author_id="slack:user:1") for i, box in enumerate(boxes)]
    with SqliteStore(path, [ScopedBM25()]) as store:
        store.apply(SyncBatch("slack", NOW, containers=boxes, items=items,
                              principals=[Principal("slack:user:1", "slack", "user", "Asha")]))
        store.record_sync("slack", NOW)
        who = Session("agent", Caller(store.person_of("slack:user:1"), Grant(private=True)))
        tools = ContextTools(store, SearchPipeline(store, ScopedBM25()))
        statements, rows = work.statements, work.rows
        answer = tools.search_context(who, ["retry"], limit=25)
        assert (len(answer["results"]), answer["coverage"].keys()) == (25, {"slack"})
        return work.statements - statements, work.rows - rows


def test_a_search_over_many_containers_runs_no_more_statements_and_fetches_no_more_rows(tmp_path, work):
    """Every row fetched hands over the interpreter lock, which slows searches running at the same time."""
    few = search(tmp_path / "few.db", work, 30)
    many = search(tmp_path / "many.db", work, 600)
    assert many[0] <= few[0] < 150
    assert many[1] <= few[1] < 500


def test_blobs_joined_in_sqlite_keep_every_byte():
    db = sqlite3.connect(":memory:")
    blobs = [bytes(range(256)), b"\xff\xfe\x00", b"\x00\x00", bytes(reversed(range(256)))]
    db.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, data BLOB)")
    db.executemany("INSERT INTO t(data) VALUES(?)", [(b,) for b in blobs])
    [(ids, data)] = db.execute(f"SELECT json_group_array(id), {joined('data')} FROM t")
    assert data == b"".join(blobs[i - 1] for i in json.loads(ids))


def test_visible_text_is_not_checked_character_by_character(monkeypatch):
    checked = []
    hidden = tools_module._hidden
    monkeypatch.setattr(tools_module, "_hidden", lambda c: checked.append(c) or hidden(c))
    text = "Déploiement terminé 👍\n" * 1000
    assert clean(text) == text
    assert len(checked) <= len(set(text))


def test_a_later_search_reuses_the_connection_and_still_sees_what_changed(tmp_path, monkeypatch):
    """Opening a connection maps the file again, which costs more than much of a search."""
    readers = Acl("restricted", frozenset({"slack:user:1"}), NOW)
    box = Container("slack:channel:1", "slack", "channel", "c", readers)
    hers = Principal("slack:user:1", "slack", "user", "Asha")

    def message(n):
        return Item(f"slack:msg:{n}", "slack", box.id, "message", "", "retry", NOW, NOW, author_id=hers.id)

    with SqliteStore(tmp_path / "s.db", [ScopedBM25()]) as store:
        store.apply(SyncBatch("slack", NOW, containers=[box], items=[message(1)], principals=[hers]))
        tools = ContextTools(store, SearchPipeline(store, ScopedBM25()))
        who = Session("agent", Caller(store.person_of(hers.id), Grant(private=True)))

        def found():
            return len(tools.search_context(who, ["retry"])["results"])

        assert found() == 1
        opened, connect = [], sqlite3.connect
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: opened.append(a) or connect(*a, **k))
        store.apply(SyncBatch("slack", NOW, items=[message(2)]))
        assert found() == 2
        shut = Container(box.id, "slack", "channel", "c", Acl("restricted", frozenset(), datetime.now(UTC)))
        store.apply(SyncBatch("slack", datetime.now(UTC), containers=[shut]))
        assert found() == 0
        assert not opened


def test_only_one_search_connection_is_kept_and_closing_the_store_closes_it(tmp_path):
    """Each connection keeps what it has read mapped, so many idle ones make searching slower."""
    with SqliteStore(tmp_path / "s.db", [ScopedBM25()]) as store:
        with store.snapshot() as first, store.snapshot() as second:
            pass
        kept = []
        for db in (first, second):
            try:
                db.execute("SELECT 1")
                kept.append(db)
            except sqlite3.ProgrammingError:
                pass
        assert len(kept) == 1
        with store.snapshot() as again:
            assert again is kept[0]
    with pytest.raises(sqlite3.ProgrammingError):
        again.execute("SELECT 1")

