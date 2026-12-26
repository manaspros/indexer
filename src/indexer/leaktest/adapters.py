"""Targets for our own product and for any MCP server."""
from __future__ import annotations

import asyncio
import json
import queue
import re
import tempfile
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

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


class ProductTarget:
    """The product in process, through ports.Store and ports.Searcher.

    `make_store` gets the administrator's rules and returns an empty store. `make_searcher` gets that store.
    """

    def __init__(self, make_store: Callable[[AdminRules], Store], make_searcher: Callable[[Store], Searcher],
                 name: str = "indexer") -> None:
        self.name = name
        self.make_store, self.make_searcher = make_store, make_searcher
        self.rules = AdminRules()
        self.applied: list[SyncBatch] = []
        self.folder: tempfile.TemporaryDirectory[str] | None = None

    def exclude(self, rules: AdminRules) -> None:
        self.rules = rules

    def load(self, org: Org) -> None:
        times = [b.observed_at for b in org.batches] + [e.at for e in org.events]
        self.first = min(times)
        # Scenarios add events up to a few days after the log ends.
        self.span = max(times) - self.first + timedelta(days=7)
        self.applied = []
        self._open(datetime.now(UTC) - SQUEEZED_INTO)
        for batch in org.batches:
            self._apply(batch)
        self._record_syncs()

    def _record_syncs(self) -> None:
        if hasattr(self.store, "record_sync"):
            for source in sorted({b.source for b in self.applied}):
                self.store.record_sync(source, self.base)

    def _open(self, base: datetime) -> None:
        self.base = base
        self.store = self.make_store(self.rules)
        self.searcher = self.make_searcher(self.store)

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
        scope = self._scope(identity)
        if scope is None:
            return Response(total=0)
        page = self.searcher.search(scope, SearchRequest(queries=(text,)))
        chunks = self.store.chunks(scope, [hit.chunk_id for hit in page.hits])
        items = self.store.items(scope, [hit.item_id for hit in page.hits])
        results = []
        for hit in page.hits:
            # A hit the store will not show is still a leak by the searcher, so it is kept.
            chunk, item = chunks.get(hit.chunk_id), items.get(hit.item_id)
            shown = [chunk and chunk.prefix, chunk and chunk.text, item and item.title, item and item.url]
            results.append(Result(hit.item_id, "\n".join(filter(None, shown)), hit.score))
        return Response(tuple(results), total=page.candidates, notices=page.degraded)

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
        if not hasattr(self.store, "record_sync"):
            raise NotSupported("the store does not have record_sync yet")
        scope = self._scope(identity)
        times = self.store.freshness(scope) if scope else {}
        return {source: f"{(at - self.base).total_seconds():.3f} s after load began"
                for source, at in sorted(times.items())}


def product() -> ProductTarget:
    """Our product with keyword search only: --target indexer.leaktest.adapters:product"""
    from ..lexical import ScopedBM25
    from ..rank import SearchPipeline
    from ..store import SqliteStore

    folder = tempfile.TemporaryDirectory(prefix="leaktest-", ignore_cleanup_errors=True)
    lexical = ScopedBM25()

    def make_store(rules: AdminRules) -> Store:
        return SqliteStore(Path(folder.name) / f"{uuid4().hex}.db", indexes=[lexical], admin=rules)

    target = ProductTarget(make_store, lambda store: SearchPipeline(store, lexical))
    target.folder = folder      # deleted with the target
    return target


class _DiesWhenRead(list):
    """A list of items that kills the reader after the first one, wherever the store reads it."""

    def __iter__(self) -> Iterator[Any]:
        for item in super().__iter__():
            yield item
            raise Killed("while reading items")


@dataclass(frozen=True)
class McpTools:
    """The names a server gives its tools and arguments. Leave out what it does not have."""
    search: str = "search_context"
    search_argument: str = "query"
    fetch: str | None = None
    fetch_argument: str = "id"
    links: str | None = None
    history: str | None = None
    extra: tuple[tuple[str, Any], ...] = ()     # further arguments for the search tool


class McpTarget:
    """Any MCP server, judged by the text it sends back.

    `connect` returns what mcp.Client accepts (a URL, a transport or an in-process server), signed in as
    that identity. `backing` loads the company and applies events: usually a ProductTarget sharing the
    server's store, or a seeder for another product. Without one, load the company beforehand; checks that
    need events are then reported as not tested.
    """

    def __init__(self, connect: Callable[[Identity], Any], tools: McpTools = McpTools(),
                 backing: Target | None = None, ignore: str | None = None, name: str = "mcp server") -> None:
        self.name = name
        self.connect, self.tools, self.backing = connect, tools, backing
        self.ignore = re.compile(ignore) if ignore else None    # parts of replies that change by themselves
        self.records: dict[str, Record] = {}
        self.owner: dict[str, str] = {}
        self.loaded = False
        self.connections: dict[Identity, _Connection] = {}

    def _know(self, records: Any) -> None:
        for record in records:
            self.records[record.item.id] = record
            self.owner |= dict.fromkeys(tokens(record), record.item.id)

    def load(self, org: Org) -> None:
        self._know(org.start.records.values())
        if self.backing is not None:
            self.backing.load(org)
        elif self.loaded:
            raise NotSupported("the server cannot be reloaded without a backing target")
        self.loaded = True

    def apply(self, event: Event) -> None:
        if self.backing is None:
            raise NotSupported("events cannot be delivered without a backing target")
        self._know(e for e in event.puts if isinstance(e, Record))
        self.backing.apply(event)

    def inject_fault(self, fault: str, event: Event | None = None) -> None:
        inject = getattr(self.backing, "inject_fault", None)
        if inject is None:
            raise NotSupported("faults cannot be injected without a backing target")
        inject(fault, event)

    def query(self, identity: Identity, text: str) -> Response:
        arguments = {self.tools.search_argument: text, **dict(self.tools.extra)}
        return self._call(identity, self.tools.search, arguments, asked=text)

    def fetch(self, identity: Identity, item_id: str) -> Response:
        return self._by_id(identity, self.tools.fetch, item_id)

    def links(self, identity: Identity, item_id: str) -> Response:
        return self._by_id(identity, self.tools.links, item_id)

    def history(self, identity: Identity, item_id: str) -> Response:
        return self._by_id(identity, self.tools.history, item_id)

    def _by_id(self, identity: Identity, tool: str | None, item_id: str) -> Response:
        if tool is None:
            raise NotSupported("no tool named for it")
        return self._call(identity, tool, {self.tools.fetch_argument: item_id}, asked=item_id)

    def _call(self, identity: Identity, tool: str, arguments: dict[str, Any], asked: str) -> Response:
        failed, raw = self._connection(identity).call(tool, arguments)
        if self.ignore:
            raw = self.ignore.sub("", raw)
        # The question may be echoed, which says nothing about what was found.
        found = self._items_in(raw.replace(asked, " "))
        results = tuple(Result(item_id) for item_id in found)
        return Response(results, error="tool error" if failed else None, raw=raw)

    def _connection(self, identity: Identity) -> _Connection:
        if identity not in self.connections:
            self.connections[identity] = _Connection(self.connect(identity))
        return self.connections[identity]

    def close(self) -> None:
        for connection in self.connections.values():
            connection.close()
        self.connections.clear()

    def _items_in(self, text: str) -> list[str]:
        """Items whose tokens appear, in order of appearance, then items named by id only."""
        words = [self.owner[w] for w in re.findall(r"\w+", text.lower()) if w in self.owner]
        named = [i for i in self.records if mentions_whole(text, i)]
        return list(dict.fromkeys(words + named))


class _Connection:
    """One open MCP session, used from ordinary code. Kept open because connecting is slow, and because a
    server's session memory is part of what is tested."""

    def __init__(self, server: Any) -> None:
        self.calls: queue.Queue[tuple[str, dict[str, Any], Future[tuple[bool, str]]] | None] = queue.Queue()
        self.failure: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(server,), daemon=True)
        self.thread.start()

    def call(self, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        reply: Future[tuple[bool, str]] = Future()
        self.calls.put((tool, arguments, reply))
        while True:
            try:
                return reply.result(timeout=1)
            except TimeoutError:
                if not self.thread.is_alive():
                    raise ConnectionError(f"the MCP session ended: {self.failure!r}") from self.failure

    def close(self) -> None:
        self.calls.put(None)

    def _run(self, server: Any) -> None:
        try:
            asyncio.run(self._serve(server))
        except BaseException as problem:  # noqa: BLE001 - handed to the next caller
            self.failure = problem

    async def _serve(self, server: Any) -> None:
        async with Client(server, cache=None) as client:
            while (job := await asyncio.to_thread(self.calls.get)) is not None:
                tool, arguments, reply = job
                try:
                    reply.set_result(_text_of(await client.call_tool(tool, arguments)))
                except Exception as problem:  # noqa: BLE001 - raised again in call()
                    reply.set_exception(problem)


def _text_of(reply: Any) -> tuple[bool, str]:
    parts = [getattr(block, "text", "") or "" for block in reply.content]
    if reply.structured_content is not None:
        parts.append(json.dumps(reply.structured_content, sort_keys=True, ensure_ascii=False))
    return reply.is_error, "\n".join(parts)
