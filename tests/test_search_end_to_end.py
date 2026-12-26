"""The real store, keyword index and pipeline together: search follows access as it changes."""
from datetime import UTC, datetime, timedelta

from indexer.knowledge import extract_refs
from indexer.lexical import ScopedBM25
from indexer.models import Acl, Caller, Container, Grant, Item, Principal, SearchRequest, SyncBatch
from indexer.rank import SearchPipeline
from indexer.store import SqliteStore

NOW = datetime.now(UTC)


def batch(at, members, **kw):
    acl = Acl("restricted", frozenset(members), at)
    return SyncBatch("slack", at, containers=[
        Container("slack:c:open", "slack", "channel", "#open", Acl("members", frozenset(), at)),
        Container("slack:c:priv", "slack", "channel", "#priv", acl)], **kw)


def test_search_follows_access(tmp_path):
    lexical = ScopedBM25()
    store = SqliteStore(tmp_path / "x.db", indexes=[lexical], extract_refs=extract_refs)
    pipeline = SearchPipeline(store, lexical)
    people = [Principal(f"slack:user:{n}", "slack", "user", n, f"{n}@example.com", True)
              for n in ("asha", "ben")]
    item = [Item(f"slack:msg:{c}", "slack", f"slack:c:{c}", "message", "", f"billing migration {c}", NOW, NOW)
            for c in ("open", "priv")]
    store.apply(batch(NOW, ["slack:user:asha"], principals=people, items=item))

    def found(name, grant):
        scope = store.resolve_scope(Caller(store.person_for_email(f"{name}@example.com"), grant))
        page = pipeline.search(scope, SearchRequest(("billing migration",)))
        return {h.item_id.rsplit(":", 1)[1] for h in page.hits}, page.candidates

    private = Grant(private=True)
    assert found("asha", private) == ({"open", "priv"}, 2)
    assert found("asha", Grant()) == ({"open"}, 1)          # her agent, without private access
    assert found("ben", private) == ({"open"}, 1)

    store.apply(batch(NOW + timedelta(seconds=1), []))      # asha is removed from the channel
    assert found("asha", private) == ({"open"}, 1)
    store.apply(batch(NOW, ["slack:user:asha"]))            # an older list arrives late
    assert found("asha", private) == ({"open"}, 1)
