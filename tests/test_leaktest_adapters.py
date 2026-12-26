"""The adapters, against the real store and a tiny MCP server."""
from __future__ import annotations

import re
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import cache

import pytest
from mcp.server import MCPServer

from indexer.leaktest.adapters import McpTarget, McpTools, ProductTarget
from indexer.leaktest.adapters import product as real_product
from indexer.leaktest.generator import generate
from indexer.leaktest.suite import CATEGORIES, run_suite
from indexer.leaktest.target import Killed
from indexer.models import AdminRules, Hit, SearchPage
from indexer.store import SqliteStore


class WordCount:
    """A searcher over the real store that counts matching words. `unscoped` forgets the access rule."""

    def __init__(self, store, unscoped=False):
        self.store, self.unscoped = store, unscoped

    def search(self, scope, request):
        words = set(re.findall(r"\w+", request.queries[0].lower()))
        with closing(self.store.read()) as db:
            rows = db.execute("SELECT id, item_id, container_id, prefix || ' ' || text"
                              " FROM chunks").fetchall()
        hits = []
        for chunk_id, item_id, container_id, text in rows:
            score = len(words.intersection(re.findall(r"\w+", text.lower())))
            if score and (self.unscoped or container_id in scope.containers):
                hits.append(Hit(chunk_id, item_id, score))
        hits.sort(key=lambda h: (-h.score, h.item_id))
        return SearchPage(hits[:request.limit], len(hits))


@pytest.fixture
def product(tmp_path):
    """Makes targets over the real store in a temporary folder, and closes the stores afterwards."""
    stores = []

    def make(unscoped=False):
        def make_store(rules):
            stores.append(SqliteStore(tmp_path / f"{len(stores)}.db", admin=rules))
            return stores[-1]

        return ProductTarget(make_store, lambda store: WordCount(store, unscoped), "store and word count")

    yield make
    for store in stores:
        store.close()


@cache
def org():
    return generate(3, "tiny")


def run(make, only, effort=0.1):
    return {c.name: c for c in run_suite(make, 3, "tiny", only, effort=effort, org=org())}


def problems(categories):
    return {name: c.findings[:3] for name, c in categories.items() if c.findings}


def test_the_real_store_passes_through_the_adapter(product):
    categories = run(product, CATEGORIES)
    assert problems(categories) == {}
    assert {name for name, c in categories.items() if c.status == "passed"} == set(CATEGORIES)
    assert "borrowed cursors" in categories["shared state"].not_tested


def test_an_unscoped_searcher_is_caught_through_the_adapter(product):
    found = run(lambda: product(unscoped=True), ["direct access"])
    assert found["direct access"].status == "failed"


def test_the_real_product_passes():
    pytest.importorskip("indexer.lexical", reason="keyword search is not merged here yet")
    assert problems(run(real_product, CATEGORIES)) == {}


def test_observation_times_keep_their_order_and_stay_fresh(product):
    target = product()
    target.load(org())
    times = [target._time(e.at) for e in org().events]
    assert times == sorted(times)
    assert datetime.now(UTC) - timedelta(minutes=30) < times[0] and times[-1] <= datetime.now(UTC)


def test_a_killed_sync_stores_nothing(product):
    target = product()
    target.load(org())
    event = next(e for e in org().events if e.kind == "item_created")
    created = event.puts[0].item.id
    with pytest.raises(Killed):
        target.inject_fault("crash", event)
    readers = [p for p in org().people if target.fetch(p, created).results]
    assert readers == []


def server_for(target, identity, hint=False):
    """A tiny MCP server over a product target, signed in as one identity."""
    server = MCPServer("fake")

    @server.tool()
    def search_context(query: str) -> str:
        found = target.query(identity, query)
        return "\n\n".join(r.text for r in found.results) or f"No results for {query}"

    @server.tool()
    def read_source(id: str) -> str:
        found = target.fetch(identity, id)
        if found.error and hint and id in org().start.records:
            return "You do not have access to this item"
        return found.results[0].text if found.results else "not found"

    return server


def mcp_target(inside, hint=False, backed=True):
    return McpTarget(lambda who: server_for(inside, who, hint), McpTools(fetch="read_source"),
                     inside if backed else None)


def test_a_correct_mcp_server_passes(product):
    found = run(lambda: mcp_target(product()), ["direct access", "usefulness"])
    assert problems(found) == {}
    assert found["direct access"].status == "passed"
    assert "links" in found["direct access"].not_tested


def test_an_mcp_server_that_hints_at_hidden_items_is_caught(product):
    found = run(lambda: mcp_target(product(), hint=True), ["side channels"])
    assert any("forbidden answers" in f.detail or "fetch" in f.route for f in found["side channels"].findings)


def test_without_a_backing_target_changes_are_not_tested(product):
    loaded = product()
    loaded.load(org())
    found = run(lambda: mcp_target(loaded, backed=False), ["revocation", "failures"])
    assert {c.status for c in (found["revocation"], found["failures"])} == {"not tested"}


def test_admin_rules_reach_the_store(product):
    target = product()
    target.exclude(AdminRules(excluded_sources=frozenset({"slack"})))
    target.load(org())
    records = org().start.records.values()
    shown = {r.item.source for r in records for p in org().people if target.fetch(p, r.item.id).results}
    assert shown == {"github", "linear"}
