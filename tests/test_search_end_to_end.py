"""The real store, keyword index and pipeline together: search follows access as it changes."""
from datetime import UTC, datetime, timedelta

from indexer.knowledge import exact_items, extract_refs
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


def test_channel_ids_mentioned_in_slack_text_cannot_be_probed(tmp_path):
    """C0SECRET exists but asha can't read it, C0OPEN she can, C0MADEUP does not exist."""
    lexical = ScopedBM25()
    store = SqliteStore(tmp_path / "x.db", indexes=[lexical], extract_refs=extract_refs)
    pipeline = SearchPipeline(store, lexical)

    def channel(id, name, *readers):
        return Container(f"slack:channel:{id}", "slack", "channel", name,
                         Acl("restricted", frozenset(readers), NOW))

    def message(n, channel, body, title="", thread=None):
        return Item(f"slack:msg:{channel}/{n}", "slack", f"slack:channel:{channel}", "message", title, body,
                    NOW, NOW, url=f"https://x.slack.com/archives/{channel}/p{n}", thread_id=thread)

    root = message(1, "C0OPEN", "moved to <#C0SECRET> and <#C0OPEN|open>", "asha: moved to <#C0SECRET>")
    store.apply(SyncBatch(
        "slack", NOW, principals=[Principal("slack:user:asha", "slack", "user", "asha")],
        containers=[channel("C0OPEN", "general", "slack:user:asha"), channel("C0SECRET", "plans")],
        items=[root, message(2, "C0OPEN", "thanks", thread=root.id),
               message(3, "C0OPEN", "x" * 1495 + "<#C0SECRET> <#C0OPEN>"),
               message(4, "C0SECRET", "hidden text about <#C0SECRET>")]))
    scope = store.resolve_scope(Caller(store.person_of("slack:user:asha"), Grant(private=True)))
    assert scope.containers == {"slack:channel:C0OPEN"}
    assert pipeline.search(scope, SearchRequest(("moved",))).hits, "ordinary words are still found"

    def answers(id):
        forms = [id, id.lower(), f"<#{id}>", f"#{id}", f"moved to {id}", f"slack:channel:{id}"]
        searches = [pipeline.search(scope, request) for form in forms
                    for request in (SearchRequest((form,)), SearchRequest((), (form,)),
                                    SearchRequest(("moved",), (form,)))]
        return [(page.candidates, page.exact_matches, [hit.item_id for hit in page.hits])
                for page in searches]

    def lookups(id):
        container, item = f"slack:channel:{id}", f"slack:msg:{id}/4"
        keys = [id, f"<#{id}>", container, item, f"https://x.slack.com/archives/{id}/p4",
                f"https://x.slack.com/archives/{id}"]
        return [store.find(scope, keys), store.recheck(scope, keys), store.items(scope, keys),
                store.names(scope, keys), exact_items(store, scope, id),
                exact_items(store, scope, f"<#{id}>"),
                *(call(scope, key) for key in keys for call in (store.links, store.thread, store.changes))]

    assert answers("C0SECRET") == answers("C0OPEN") == answers("C0MADEUP")
    assert lookups("C0SECRET") == lookups("C0MADEUP")
    assert not any(lookups("C0SECRET"))
    assert store.items(scope, [root.id])[root.id].body == root.body, "the stored body keeps the reference"
