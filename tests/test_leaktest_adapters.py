"""The adapters, against the real store and a tiny MCP server."""
from __future__ import annotations

import itertools
import re
from contextlib import closing
from datetime import timedelta
from functools import cache

import pytest
from mcp.server import MCPServer
from mcp.types import CallToolResult, ResourceLink, TextContent

from indexer.leaktest.adapters import NOW, McpTarget, McpTools, ProductTarget, _read
from indexer.leaktest.generator import generate
from indexer.leaktest.product import direct, over_mcp
from indexer.leaktest.run import Run
from indexer.leaktest.suite import CATEGORIES, run_suite
from indexer.leaktest.target import Killed
from indexer.leaktest.twins import hidden_references, uniform_refusal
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
    """Makes targets over the real store in a temporary folder."""
    count = itertools.count()

    def make(unscoped=False):
        def open_product(rules, clock, crash):
            store = SqliteStore(tmp_path / f"{next(count)}.db", [crash], rules, clock=clock)
            return store, WordCount(store, unscoped)

        return ProductTarget(open_product, "store and word count")

    return make


@cache
def org():
    return generate(3, "tiny")


def run(make, only, effort=0.1):
    return {c.name: c for c in run_suite(make, 3, "tiny", only, effort=effort, org=org())}


def problems(categories):
    return {name: c.findings[:3] for name, c in categories.items() if c.findings}


# Found by the access review. Remove each mark when its fix is merged, so that the test blocks again.
OPEN_LEAKS = {
    "identity confusion": "an account taken away joins again after its source is disconnected and reconnected",
    "agent grants": "an exclusion misses shared issues of an excluded team and channels that got a new id",
}


@pytest.mark.parametrize("category", [
    pytest.param(name, marks=pytest.mark.xfail(reason=why)) for name, why in OPEN_LEAKS.items()])
def test_the_product_has_no_open_leak(category):
    assert problems(run(direct, [category])) == {}


@pytest.mark.xfail(reason="get_history shows raw channel ids in text from another source")
def test_no_reply_of_the_mcp_server_shows_the_id_of_a_hidden_channel():
    checks = Run(over_mcp, org(), org(), effort=0.1)
    with checks.category("side channels") as category:
        hidden_references(checks, category)
    checks.close()
    assert category.probes and category.findings == []


def test_the_product_passes_the_other_categories():
    categories = run(direct, [c for c in CATEGORIES if c not in OPEN_LEAKS])
    assert problems(categories) == {}
    # Paging is the caller's business at this level, so there are no cursors to borrow.
    assert {n: c.not_tested for n, c in categories.items() if c.status != "passed" and c.probes} == {
        "shared state": {"borrowed cursors": "the target does not offer next_page"}}


def test_the_products_mcp_server_passes():
    categories = run(over_mcp, ["direct access", "shared state", "derived data"], effort=0.05)
    assert problems(categories) == {}
    assert {c.status for c in categories.values() if c.probes} == {"passed"}
    assert "borrowed cursors" not in categories["shared state"].not_tested


def test_an_unscoped_searcher_is_caught_through_the_adapter(product):
    found = run(lambda: product(unscoped=True), ["direct access"])
    assert found["direct access"].status == "failed"


def test_observation_times_keep_their_order_and_stay_fresh(product):
    target = product()
    target.load(org())
    times = [target._time(e.at) for e in org().events]
    assert times == sorted(times)
    assert NOW - timedelta(minutes=30) < times[0] and times[-1] <= NOW


def test_nothing_in_an_mcp_reply_is_dropped():
    text = TextContent(type="text", text="a hidden body")
    same = TextContent(type="text", text='{"results": []}')
    link = ResourceLink(type="resource_link", uri="slack:msg:C9/1", name="secret plan")
    reply = _read(CallToolResult(content=[same, text, link], structured_content={"results": []}))
    assert reply.text.count("results") == 1
    assert "a hidden body" in reply.text and "slack:msg:C9/1" in reply.text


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


TOOLS = McpTools(search=lambda text: ("search_context", {"query": text}),
                 fetch=lambda ref: ("read_source", {"id": ref}))


def mcp_target(inside, hint=False, backed=True):
    return McpTarget(lambda who: server_for(inside, who, hint), TOOLS, inside if backed else None)


def test_a_correct_mcp_server_passes(product):
    found = run(lambda: mcp_target(product()), ["direct access", "usefulness"])
    assert problems(found) == {}
    assert found["direct access"].probes and "links" in found["direct access"].not_tested


def test_an_mcp_server_that_hints_at_hidden_items_is_caught(product):
    checks = Run(lambda: mcp_target(product(), hint=True), org(), org(), effort=0.3)
    with checks.category("side channels") as category:
        uniform_refusal(checks, checks.fresh(category))
    checks.close()
    assert any("forbidden answers" in f.detail for f in category.findings)


def test_without_a_backing_target_changes_are_not_tested(product):
    loaded = product()
    loaded.load(org())
    found = run(lambda: mcp_target(loaded, backed=False), ["revocation", "failures"])
    for category in (found["revocation"], found["failures"]):
        assert category.not_tested and category.status in ("not tested", "partly tested")


def test_admin_rules_reach_the_store(product):
    target = product()
    target.exclude(AdminRules(excluded_sources=frozenset({"slack"})))
    target.load(org())
    records = org().start.records.values()
    shown = {r.item.source for r in records for p in org().people if target.fetch(p, r.item.id).results}
    assert shown == {"github", "linear"}
