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

    def sync(self, cursor, incarnation):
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
