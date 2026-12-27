"""An in-memory store and searcher that follow ports.py, for testing the server on its own."""
import re
from datetime import UTC, datetime

from indexer.models import Chunk, Hit, Item, Link, Scope, SearchPage

T1 = datetime(2026, 11, 2, 9, tzinfo=UTC)
T2 = datetime(2026, 11, 3, 9, tzinfo=UTC)


def item(id, container, body="hello", **kwargs):
    source = id.split(":")[0]
    values = {"kind": "message", "title": f"Title of {id}", "created_at": T1, "updated_at": T2,
              "author_id": f"{source}:user:1", "url": f"https://{source}.example/{id}"} | kwargs
    return Item(id=id, source=source, container_id=container, body=body, **values)


class FakeStore:
    def __init__(self, readers, items=(), private=()):
        self.readers = {c: set(people) for c, people in readers.items()}
        self.private = set(private)
        self.all = {i.id: i for i in items}
        self.link_list, self.change_list = [], []
        self.chunk_size = None          # cut bodies into chunks of this many characters
        self.before_recheck = lambda: None

    def allowed(self, caller):
        def ok(container):
            source, grant = container.split(":")[0], caller.grant
            return (caller.person_id in self.readers[container]
                    and (grant.sources is None or source in grant.sources)
                    and (caller.session_sources is None or source in caller.session_sources)
                    and (container not in self.private or grant.private or container in grant.containers))
        return frozenset(c for c in self.readers if ok(c))

    def resolve_scope(self, caller):
        return Scope(caller, self.allowed(caller), 1)

    def _can(self, scope, item_id):
        found = self.all.get(item_id)
        return found is not None and found.container_id in scope.containers & self.allowed(scope.caller)

    def recheck(self, scope, item_ids):
        self.before_recheck()
        return {i for i in item_ids if self._can(scope, i)}

    def items(self, scope, ids):
        return {i: self.all[i] for i in ids if self._can(scope, i)}

    def every_chunk(self):
        chunks = []
        for it in self.all.values():
            size = self.chunk_size or max(len(it.body), 1)
            masked = re.sub("<#[^>]*>", lambda m: " " * len(m[0]), it.body)     # as the store does
            for n, start in enumerate(range(0, max(len(it.body), 1), size)):
                chunks.append(Chunk(len(chunks) + 1, it.id, it.container_id, n, start, it.title,
                                    masked[start:start + size]))
        return chunks

    def chunks(self, scope, ids):
        return {c.id: c for c in self.every_chunk() if c.id in set(ids) and self._can(scope, c.item_id)}

    def thread(self, scope, thread_id):
        found = [i for i in self.all.values() if thread_id in (i.id, i.thread_id) and self._can(scope, i.id)]
        return sorted(found, key=lambda i: (i.created_at, i.id))

    def links(self, scope, item_id):
        return [k for k in self.link_list if item_id in (k.src, k.dst)
                and all(self._can(scope, i) for i in (k.src, k.dst, *k.evidence))]

    def links_among(self, scope, item_ids, rels):
        self.batched = getattr(self, "batched", 0) + 1
        found = [k for i in item_ids for k in self.links(scope, i) if k.rel in rels]
        return list(dict.fromkeys(found))

    def with_replies(self, scope, item_ids):
        return {i for i in item_ids if self._can(scope, i)
                and any(o.thread_id == i and o.id != i and self._can(scope, o.id) for o in self.all.values())}

    def changes(self, scope, item_id):
        return [c for c in self.change_list if c.item_id == item_id and self._can(scope, item_id)]

    def find(self, scope, keys):
        found = {}
        for i in self.all.values():
            for key in keys:
                if self._can(scope, i.id) and key.lower() in (i.properties.get("key", "").lower(), i.url):
                    found.setdefault(key, []).append(i.id)
        return found

    def person_of(self, principal_id):
        return None

    def names(self, scope, principal_ids):
        seen = {p for i in self.all.values() if self._can(scope, i.id)
                for p in (i.author_id, i.properties.get("assignee"))}
        return {p: f"Name of {p}" for p in principal_ids if p in seen}

    def container_names(self, scope):
        return {c: f"#{c.split(':')[-1]}" for c in scope.containers}

    def freshness(self, scope):
        return {c.split(":")[0]: T2 for c in scope.containers}

    def cursor(self, source):
        return None


class FakeSearcher:
    """Finds chunks containing any query word. Records requests."""

    def __init__(self, store):
        self.store = store
        self.requests = []
        self.degraded = ()
        self.exact_complete = True

    def search(self, scope, request):
        self.requests.append(request)
        words = [w.lower() for q in request.queries for w in q.split()]
        found = [c for c in self.store.every_chunk()
                 if c.container_id in scope.containers
                 and any(w in c.text.lower() for w in words)
                 and (request.within is None or c.item_id in request.within)]
        cut = found[request.offset:request.offset + request.limit]
        return SearchPage([Hit(c.id, c.item_id, 1.0) for c in cut], len(found),
                          len(found) if request.exact else None, degraded=self.degraded,
                          exact_complete=self.exact_complete)


def link(src, rel, dst, basis="recorded"):
    return Link(src, rel, dst, basis, (src,))
