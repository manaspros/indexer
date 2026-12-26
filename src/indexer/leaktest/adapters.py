"""Targets for our own product and for any MCP server."""
from __future__ import annotations

import asyncio
import json
import queue
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp import Client

from ..models import AdminRules, Caller, Container, Grant, SearchRequest, SyncBatch
from ..ports import Searcher, Store
from .run import mentions_whole, tokens, without
from .target import Killed, NotSupported, Response, Result, Target
from .world import Event, Identity, Org, Record

# The company's events span weeks, but the product hides access data older than an hour. The product gets a
# clock that stands still, and observation times are squeezed into the minutes before it, in the same order.
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SQUEEZED_INTO = timedelta(minutes=20)
LATER_THAN_ANY_LIMIT = timedelta(days=30)


class CrashingIndex:
    """A chunk index that, when armed, kills the store halfway through a transaction."""

    def __init__(self) -> None:
        self.armed = False

    def create(self, db: Any) -> None: ...
    def remove(self, db: Any, chunks: Any) -> None: ...

    def add(self, db: Any, chunks: Any) -> None:
        if self.armed:
            self.armed = False
            assert db.in_transaction and db.total_changes, "nothing was written before the crash"
            raise Killed("while indexing an item")

    def search(self, *_: Any) -> list[Any]:
        return []


OpenProduct = Callable[[AdminRules, Callable[[], datetime], CrashingIndex], tuple[Store, Searcher]]


class ProductTarget:
    """The product in process, through ports.Store and ports.Searcher.

    `open_product` gets the administrator's rules, a clock and one more index for the store. It returns an
    empty store that uses them, with its searcher.
    """

    def __init__(self, open_product: OpenProduct, name: str = "indexer") -> None:
        self.name = name
        self.open_product = open_product
        self.rules = AdminRules()
        self.store: Store | None = None

    def exclude(self, rules: AdminRules) -> None:
        self.rules = rules

    def load(self, org: Org) -> None:
        times = [b.observed_at for b in org.batches] + [e.at for e in org.events]
        self.first = min(times)
        # Scenarios add events up to a few days after the log ends.
        self.span = max(times) - self.first + timedelta(days=7)
        self.close()
        self.now, self.crash = NOW, CrashingIndex()
        self.signed_in: dict[str, str] = {}     # by email: person ids that outlive a change of accounts
        self.store, self.searcher = self.open_product(self.rules, lambda: self.now, self.crash)
        for batch in org.batches:
            self.store.apply(self._shifted(batch))
        for source in sorted({b.source for b in org.batches}):
            self.store.record_sync(source, NOW - SQUEEZED_INTO)

    def close(self) -> None:
        if self.store is not None and hasattr(self.store, "close"):
            self.store.close()
        self.store = None

    def _time(self, at: datetime) -> datetime:
        return NOW - SQUEEZED_INTO + (at - self.first) / self.span * SQUEEZED_INTO

    def _shifted(self, batch: SyncBatch) -> SyncBatch:
        def container(c: Container) -> Container:
            return replace(c, acl=replace(c.acl, observed_at=self._time(c.acl.observed_at)))

        return replace(batch, observed_at=self._time(batch.observed_at),
                       containers=[container(c) for c in batch.containers])

    def apply(self, event: Event) -> None:
        self.store.apply(self._shifted(event.batch))

    def inject_fault(self, fault: str, event: Event | None = None) -> None:
        if fault == "sync_stopped":
            self.now += LATER_THAN_ANY_LIMIT
        elif fault == "crash" and event is not None:
            self.crash.armed = True
            self.store.apply(self._shifted(event.batch))
            raise RuntimeError("the store finished without reaching the injected crash")
        else:
            raise NotSupported(fault)

    def separate(self, identity: Identity, account_id: str) -> bool:
        person = self.store.person_for_email(identity.email)
        if person is None:
            return False
        try:
            self.store.unlink_person(person, account_id)    # type: ignore[attr-defined]
        except ValueError:
            return False        # the person is named after this account
        self.signed_in[identity.email] = person
        return True

    def disconnect(self, source: str) -> None:
        self.store.forget_source(source)        # type: ignore[attr-defined]

    def _scope(self, identity: Identity):
        person = self.signed_in.get(identity.email) or self.store.person_for_email(identity.email)
        if person is None:
            return None
        grant = identity.grant if identity.grant is not None else Grant(private=True)
        return self.store.resolve_scope(Caller(person, grant, identity.session_sources))

    def query(self, identity: Identity, text: str) -> Response:
        return self._search(identity, text, SearchRequest(queries=(text,)))

    def exact(self, identity: Identity, text: str) -> Response:
        return self._search(identity, text, SearchRequest(queries=(), exact=(text,)))

    def _search(self, identity: Identity, text: str, request: SearchRequest) -> Response:
        if not text.strip():
            return Response(error="empty question")     # SearchPipeline refuses these for everyone alike
        scope = self._scope(identity)
        if scope is None:
            return Response(total=0)
        page = self.searcher.search(scope, request)
        chunks = self.store.chunks(scope, [hit.chunk_id for hit in page.hits])
        items = self.store.items(scope, [hit.item_id for hit in page.hits])
        results = []
        for hit in page.hits:
            # A hit the store will not show is still a leak by the searcher, so it is kept.
            chunk, item = chunks.get(hit.chunk_id), items.get(hit.item_id)
            text = chunk and chunk.text
            if chunk and item:      # chunk.text is for the index; readers are shown the item's own text
                text = item.body[chunk.start:chunk.start + len(chunk.text)]
            shown = [chunk and chunk.prefix, text, item and item.title, item and item.url]
            results.append(Result(hit.item_id, "\n".join(filter(None, shown)), hit.score))
        counts = (page.candidates, page.exact_matches, page.exact_complete)
        return Response(tuple(results), total=counts, notices=page.degraded)

    def fetch(self, identity: Identity, item_id: str) -> Response:
        scope = self._scope(identity)
        item = self.store.items(scope, [item_id]).get(item_id) if scope else None
        if item is None:
            return Response(error="not found")
        shown = [item.title, item.body, item.url, item.author_id, json.dumps(item.properties, default=str)]
        return Response((Result(item.id, "\n".join(filter(None, shown))),))

    def links(self, identity: Identity, item_id: str) -> Response:
        scope = self._scope(identity)
        return Response(links=tuple(sorted(self.store.links(scope, item_id), key=repr)) if scope else ())

    def history(self, identity: Identity, item_id: str) -> Response:
        scope = self._scope(identity)
        return Response(changes=tuple(sorted(self.store.changes(scope, item_id), key=repr)) if scope else ())

    def sync_status(self, identity: Identity) -> dict[str, str]:
        scope = self._scope(identity)
        times = self.store.freshness(scope) if scope else {}
        return {source: at.isoformat() for source, at in sorted(times.items())}


Call = tuple[str, dict[str, Any]]      # a tool's name and its arguments


@dataclass(frozen=True)
class McpTools:
    """How to ask one server each kind of question. Leave out what it does not offer."""
    search: Callable[[str], Call]
    exact: Callable[[str], Call] | None = None
    fetch: Callable[[str], Call] | None = None
    links: Callable[[str], Call] | None = None
    history: Callable[[str], Call] | None = None
    next_page: Callable[[str], Call] | None = None
    cursor: str | None = None       # pattern for what a search reply returns and next_page takes back
    status: Callable[[Any], dict[str, str]] | None = None   # source status in a structured search reply
    ignore: str | None = None       # pattern for the parts of a reply that are random


class McpTarget:
    """Any MCP server, judged by the text it sends back.

    `connect` returns what mcp.Client accepts (a URL, a transport or an in-process server), signed in as that
    identity, or None if the identity cannot sign in. `backing` loads the company and applies events: usually
    the ProductTarget whose store the server uses, or a seeder for another product. Without one, load the
    company beforehand; checks that need events are then reported as not tested.
    """

    def __init__(self, connect: Callable[[Identity], Any], tools: McpTools, backing: Target | None = None,
                 name: str = "mcp server") -> None:
        self.name = name
        self.connect, self.tools, self.backing = connect, tools, backing
        self.records: dict[str, Record] = {}
        self.owner: dict[str, str] = {}
        self.connections: dict[Identity, _Connection] = {}

    def _know(self, records: Any) -> None:
        for record in records:
            self.records[record.item.id] = record
            self.owner |= dict.fromkeys(tokens(record), record.item.id)

    def _backed(self, method: str) -> Callable[..., Any]:
        found = getattr(self.backing, method, None)
        if found is None:
            raise NotSupported(f"{method} needs a backing target that offers it")
        return found

    def exclude(self, rules: AdminRules) -> None:
        self._backed("exclude")(rules)

    def load(self, org: Org) -> None:
        self._hang_up()
        self._know(org.start.records.values())
        if self.backing is not None:
            self.backing.load(org)

    def apply(self, event: Event) -> None:
        self._know(e for e in event.puts if isinstance(e, Record))
        self._backed("apply")(event)

    def inject_fault(self, fault: str, event: Event | None = None) -> None:
        self._backed("inject_fault")(fault, event)

    def separate(self, identity: Identity, account_id: str) -> bool:
        return self._backed("separate")(identity, account_id)

    def disconnect(self, source: str) -> None:
        self._backed("disconnect")(source)

    def query(self, identity: Identity, text: str) -> Response:
        return self._call(identity, self.tools.search, text)

    def exact(self, identity: Identity, text: str) -> Response:
        return self._call(identity, self.tools.exact, text)

    def fetch(self, identity: Identity, item_id: str) -> Response:
        return self._call(identity, self.tools.fetch, item_id)

    def links(self, identity: Identity, item_id: str) -> Response:
        return self._call(identity, self.tools.links, item_id)

    def history(self, identity: Identity, item_id: str) -> Response:
        return self._call(identity, self.tools.history, item_id)

    def next_page(self, identity: Identity, cursor: str) -> Response:
        return self._call(identity, self.tools.next_page, cursor)

    def sync_status(self, identity: Identity) -> dict[str, str]:
        if self.tools.status is None:
            raise NotSupported("the server's replies hold no source status")
        connection = self._connection(identity)
        if connection is None:
            return {}
        return self.tools.status(connection.call(*self.tools.search("the")).structured)

    def _call(self, identity: Identity, question: Callable[[str], Call] | None, asked: str) -> Response:
        if question is None:
            raise NotSupported("the server has no tool for it")
        connection = self._connection(identity)
        if connection is None:
            return Response(error="cannot sign in")
        reply = connection.call(*question(asked))
        cursor = re.search(self.tools.cursor, reply.text) if self.tools.cursor else None
        raw = re.sub(self.tools.ignore, "", reply.text) if self.tools.ignore else reply.text
        # The question may be echoed, which says nothing about what was found.
        found = self._items_in(without(raw, asked))
        return Response(tuple(Result(item_id) for item_id in found), cursor=cursor and cursor[1],
                        error="tool error" if reply.failed else None, raw=raw)

    def _connection(self, identity: Identity) -> _Connection | None:
        if identity not in self.connections:
            server = self.connect(identity)
            if server is None:
                return None
            self.connections[identity] = _Connection(server)
        return self.connections[identity]

    def _hang_up(self) -> None:
        for connection in self.connections.values():
            connection.close()
        self.connections.clear()

    def close(self) -> None:
        self._hang_up()
        if self.backing is not None and hasattr(self.backing, "close"):
            self.backing.close()

    def _items_in(self, text: str) -> list[str]:
        """Items whose tokens appear, in order of appearance, then items named by id only."""
        words = [self.owner[w] for w in re.findall(r"\w+", text.lower()) if w in self.owner]
        named = [i for i in self.records if mentions_whole(text, i)]
        return list(dict.fromkeys(words + named))


@dataclass(frozen=True)
class _Reply:
    failed: bool
    text: str
    structured: Any


class _Connection:
    """One open MCP session, used from ordinary code. Kept open because connecting is slow, and because a
    server's session memory is part of what is tested."""

    def __init__(self, server: Any) -> None:
        self.calls: queue.Queue[tuple[str, dict[str, Any], Future[_Reply]] | None] = queue.Queue()
        self.failure: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(server,), daemon=True)
        self.thread.start()

    def call(self, tool: str, arguments: dict[str, Any]) -> _Reply:
        future: Future[_Reply] = Future()
        self.calls.put((tool, arguments, future))
        while True:
            try:
                return future.result(timeout=1)
            except TimeoutError:
                if not self.thread.is_alive():
                    raise ConnectionError(f"the MCP session ended: {self.failure!r}") from self.failure

    def close(self) -> None:
        self.calls.put(None)
        self.thread.join(timeout=10)

    def _run(self, server: Any) -> None:
        try:
            asyncio.run(self._serve(server))
        except BaseException as problem:  # noqa: BLE001 - handed to the next caller
            self.failure = problem

    async def _serve(self, server: Any) -> None:
        async with Client(server, cache=None) as client:
            while (job := await asyncio.to_thread(self.calls.get)) is not None:
                tool, arguments, future = job
                try:
                    future.set_result(_read(await client.call_tool(tool, arguments)))
                except Exception as problem:  # noqa: BLE001 - raised again in call()
                    future.set_exception(problem)


def _read(reply: Any) -> _Reply:
    """Everything the caller gets: the structured reply, then each block that does not just repeat it."""
    parts = []
    if reply.structured_content is not None:
        parts.append(json.dumps(reply.structured_content, sort_keys=True, ensure_ascii=False))
    for block in reply.content:
        text = getattr(block, "text", None)
        if text is None:        # an embedded resource, a link or a picture
            text = block.model_dump_json(exclude={"data"})
        elif reply.structured_content and _parsed(text) in (
                reply.structured_content, reply.structured_content.get("result", reply.structured_content)):
            continue
        parts.append(text)
    return _Reply(reply.is_error, "\n".join(parts), reply.structured_content)


def _parsed(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text
