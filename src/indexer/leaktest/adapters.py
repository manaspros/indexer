"""Targets for our own product and for any MCP server."""
from __future__ import annotations

import asyncio
import json
import queue
import re
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp import Client

from ..models import AdminRules, Caller, Container, Grant, SearchRequest, SyncBatch
from ..ports import Searcher, Store
from .run import mentions_whole, tokens
from .target import Killed, NotSupported, Response, Result, Target
from .world import Event, Identity, Org, Record

# The company's events span weeks, but the product hides access data older than an hour. Observation times are
# squeezed into the minutes before the run, in the same order.
SQUEEZED_INTO = timedelta(minutes=20)
LATER_THAN_ANY_LIMIT = timedelta(days=30)
_STARTED = datetime.now(UTC)
_REUSE_FOR = timedelta(minutes=25)


def _start_of_time() -> datetime:
    """Where the squeezed times begin. The same for a while, so that twin worlds show equal sync times."""
    global _STARTED
    if datetime.now(UTC) - _STARTED > _REUSE_FOR:
        _STARTED = datetime.now(UTC)
    return _STARTED - SQUEEZED_INTO


class ProductTarget:
    """The product in process, through ports.Store and ports.Searcher.

    `open_product` gets the administrator's rules and returns an empty store with its searcher.
    """

    def __init__(self, open_product: Callable[[AdminRules], tuple[Store, Searcher]],
                 name: str = "indexer") -> None:
        self.name = name
        self.open_product = open_product
        self.rules = AdminRules()
        self.applied: list[SyncBatch] = []
        self.store: Store | None = None

    def exclude(self, rules: AdminRules) -> None:
        self.rules = rules

    def load(self, org: Org) -> None:
        times = [b.observed_at for b in org.batches] + [e.at for e in org.events]
        self.first = min(times)
        # Scenarios add events up to a few days after the log ends.
        self.span = max(times) - self.first + timedelta(days=7)
        self.applied = []
        self._open(_start_of_time())
        for batch in org.batches:
            self._apply(batch)
        self._record_syncs()

    def _record_syncs(self) -> None:
        for source in sorted({b.source for b in self.applied}):
            self.store.record_sync(source, self.base)

    def _open(self, base: datetime) -> None:
        self.close()
        self.base = base
        self.store, self.searcher = self.open_product(self.rules)

    def close(self) -> None:
        if self.store is not None and hasattr(self.store, "close"):
            self.store.close()
        self.store = None

    def _time(self, at: datetime) -> datetime:
        return self.base + (at - self.first) / self.span * SQUEEZED_INTO

    def _shifted(self, batch: SyncBatch) -> SyncBatch:
        def container(c: Container) -> Container:
            return replace(c, acl=replace(c.acl, observed_at=self._time(c.acl.observed_at)))

        return replace(batch, observed_at=self._time(batch.observed_at),
                       containers=[container(c) for c in batch.containers])

    def _apply(self, batch: SyncBatch) -> None:
        self.store.apply(self._shifted(batch))
        self.applied.append(batch)

    def apply(self, event: Event) -> None:
        self._apply(event.batch)

    def inject_fault(self, fault: str, event: Event | None = None) -> None:
        if fault == "sync_stopped":
            # The clock cannot be moved, so the same history is loaded again as if seen a month ago.
            self._open(datetime.now(UTC) - LATER_THAN_ANY_LIMIT)
            for batch in self.applied:
                self.store.apply(self._shifted(batch))
            self._record_syncs()
        elif fault == "crash" and event is not None:
            batch = self._shifted(event.batch)
            batch.items = _DiesWhenRead(batch.items)
            self.store.apply(batch)
        else:
            raise NotSupported(fault)

    def _scope(self, identity: Identity):
        person = self.store.person_for_email(identity.email)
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
            shown = [chunk and chunk.prefix, chunk and chunk.text, item and item.title, item and item.url]
            results.append(Result(hit.item_id, "\n".join(filter(None, shown)), hit.score))
        return Response(tuple(results), total=(page.candidates, page.exact_matches), notices=page.degraded)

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


class _DiesWhenRead(list):
    """A list of items that kills the reader after the first one, wherever the store reads it."""

    def __iter__(self) -> Iterator[Any]:
        for item in super().__iter__():
            yield item
            raise Killed("while reading items")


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
        self._hang_up()
        self._backed("inject_fault")(fault, event)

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
        found = self._items_in(raw.replace(asked, " "))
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
    if reply.structured_content is None:
        text = "\n".join(getattr(block, "text", "") or "" for block in reply.content)
    else:
        # The text blocks repeat the structured reply.
        text = json.dumps(reply.structured_content, sort_keys=True, ensure_ascii=False)
    return _Reply(reply.is_error, text, reply.structured_content)
