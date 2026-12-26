"""An access check that fails part-way must neither stop the import nor open anything."""
from datetime import UTC, datetime

from indexer.lexical import ScopedBM25
from indexer.models import Acl, Caller, Container, Grant, Item, Principal, SearchRequest, SyncBatch
from indexer.rank import SearchPipeline
from indexer.store import SqliteStore
from indexer.sync import Scheduler


class HalfReadable:
    """The people and one team can be read. The other team's members cannot."""
    source = "linear"

    def _batch(self, **kw):
        now = datetime.now(UTC)
        teams = [Container(f"linear:team:{t}", "linear", "team", t, acl) for t, acl in (
            ("ok", Acl("restricted", frozenset({"linear:user:asha"}), now)),
            ("bad", Acl("restricted", frozenset(), now, complete=False)))]
        asha = Principal("linear:user:asha", "linear", "user", "Asha", "asha@example.com", True)
        return SyncBatch("linear", now, containers=teams, principals=[asha], **kw)

    def access(self, sweep=True):
        yield self._batch()
        raise RuntimeError("members of one team could not be read")

    def sync(self, cursor, incarnation, reply_threads):
        now = datetime.now(UTC)
        yield self._batch(cursor="1", items=[
            Item(f"linear:issue:{t}", "linear", f"linear:team:{t}", "issue", t, "billing", now, now)
            for t in ("ok", "bad")])


def test_a_partly_failing_access_check_imports_and_stays_closed(tmp_path):
    lexical = ScopedBM25()
    store = SqliteStore(tmp_path / "x.db", indexes=[lexical])
    Scheduler(tmp_path / "x.db", store, {"linear": HalfReadable}, jitter=lambda: 0.0).run_due()
    asha = Caller(store.person_for_email("asha@example.com"), Grant(private=True))
    page = SearchPipeline(store, lexical).search(store.resolve_scope(asha), SearchRequest(("billing",)))
    assert [h.item_id for h in page.hits] == ["linear:issue:ok"]


def test_reply_threads_lists_threads_that_hold_a_reply(tmp_path):
    store, now = SqliteStore(tmp_path / "x.db"), datetime.now(UTC)

    def message(id, root, channel="slack:channel:a"):
        return Item(id, "slack", channel, "message", "", "text", now, now, thread_id=root)

    acl = Acl("members", frozenset(), now)
    store.apply(SyncBatch("slack", now, containers=[
        Container(f"slack:channel:{c}", "slack", "channel", c, acl) for c in "ab"], items=[
        message("r1", "r1"), message("r1/1", "r1"), message("r2", "r2"), message("r3/1", "r3"),
        message("r4/1", "r4", "slack:channel:b")]))
    assert store.reply_threads("slack:channel:a") == {"r1", "r3"}      # r3's root was never stored
