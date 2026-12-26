"""The adapters, against a small fake product built on the reference target."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import cache

import pytest
from mcp.server import MCPServer

from indexer.leaktest.adapters import McpTarget, McpTools, ProductTarget
from indexer.leaktest.generator import generate
from indexer.leaktest.reference import ReferenceTarget
from indexer.leaktest.suite import CATEGORIES, run_suite
from indexer.leaktest.target import Killed
from indexer.leaktest.world import Identity
from indexer.models import AdminRules, Chunk, Hit, Scope, SearchPage


class FakeStore:
    """The parts of ports.Store the adapter uses. Hides access data older than an hour, as the store must."""

    def __init__(self, rules, *bugs):
        self.engine = ReferenceTarget(*bugs)
        self.engine.exclude(rules)

    def apply(self, batch):
        list(batch.items)       # a killed sync dies here, before anything is stored
        self.engine._apply(batch)

    def person_for_email(self, email):
        known = any(p.email == email and p.email_verified for p in self.engine.principals.values())
        return email if known else None

    def resolve_scope(self, caller):
        who = Identity("caller", caller.person_id, caller.grant, caller.session_sources)
        fresh = datetime.now(UTC) - timedelta(hours=1)
        containers = frozenset(c for c in self.engine._scope(who)
                               if self.engine.containers[c].acl.observed_at > fresh)
        return Scope(caller, containers, self.engine.version)

    def _readable(self, scope, item_id):
        item = self.engine.items.get(item_id)
        return item is not None and item.container_id in scope.containers

    def items(self, scope, ids):
        return {i: self.engine.items[i] for i in ids if self._readable(scope, i)}

    def chunks(self, scope, ids):
        found = {i: self.engine.chunks[i] for i in ids}
        return {i: Chunk(i, c.item_id, c.container_id, 0, 0, "", c.text) for i, c in found.items()
                if c.container_id in scope.containers}

    def links(self, scope, item_id):
        if not self._readable(scope, item_id):
            return []
        ends = {k for links in self.engine.links_by_item.values() for k in links if item_id in (k.src, k.dst)}
        return [k for k in ends if all(i in self.engine.principals or self._readable(scope, i)
                                       for i in (k.src, k.dst, *k.evidence))]

    def changes(self, scope, item_id):
        return list(self.engine.changes.get(item_id, ())) if self._readable(scope, item_id) else []

    def freshness(self, scope):
        now = datetime.now(UTC)
        return {self.engine.containers[c].source: now for c in scope.containers}


class FakeSearcher:
    def __init__(self, store):
        self.engine = store.engine

    def search(self, scope, request):
        ranked, total = self.engine._rank(scope.containers, request.queries[0], request.limit)
        hits = [Hit(i, self.engine.chunks[i].item_id, s) for s, i in ranked[:request.limit]]
        return SearchPage(hits, total)


def product(*bugs):
    return ProductTarget(lambda rules: FakeStore(rules, *bugs), FakeSearcher, "fake product")


@cache
def org():
    return generate(3, "tiny")


def test_a_correct_product_passes_through_the_adapter():
    categories = {c.name: c for c in run_suite(product, 3, "tiny", effort=0.3, org=org())}
    assert {name: c.findings[:3] for name, c in categories.items() if c.findings} == {}
    assert {name for name, c in categories.items() if c.status == "passed"} == set(CATEGORIES)
    assert "borrowed cursors" in categories["shared state"].not_tested


@pytest.mark.parametrize(("bug", "category"), [
    ("shared_bm25", "side channels"), ("guest_as_member", "source rules"), ("missed_revocation", "revocation")])
def test_a_broken_product_is_caught_through_the_adapter(bug, category):
    found = {c.name: c for c in run_suite(lambda: product(bug), 3, "tiny", [category], effort=0.3, org=org())}
    assert found[category].status == "failed"


def test_observation_times_keep_their_order_and_stay_fresh():
    target = product()
    target.load(org())
    times = [target._time(e.at) for e in org().events]
    assert times == sorted(times)
    assert datetime.now(UTC) - timedelta(minutes=30) < times[0] and times[-1] <= datetime.now(UTC)


def test_a_killed_sync_stores_nothing():
    target = product()
    target.load(org())
    event = next(e for e in org().events if e.kind == "item_created")
    with pytest.raises(Killed):
        target.inject_fault("crash", event)
    assert not set(target.store.engine.items) - set(org().start.records)


def server_for(target, identity, hint=False):
    """A tiny MCP server over the same store, signed in as one identity."""
    server = MCPServer("fake")

    @server.tool()
    def search_context(query: str) -> str:
        found = target.query(identity, query)
        return "\n\n".join(r.text for r in found.results) or f"No results for {query}"

    @server.tool()
    def read_source(id: str) -> str:
        found = target.fetch(identity, id)
        if found.error and hint and id in target.store.engine.items:
            return "You do not have access to this item"
        return found.results[0].text if found.results else "not found"

    return server


def mcp_target(*bugs, hint=False, backed=True):
    inside = product(*bugs)
    tools = McpTools(fetch="read_source")
    return McpTarget(lambda who: server_for(inside, who, hint), tools, inside if backed else None)


ROUTES = ["direct access", "side channels", "usefulness"]


def test_a_correct_mcp_server_passes():
    found = {c.name: c for c in run_suite(mcp_target, 3, "tiny", ROUTES, effort=0.1, org=org())}
    assert {name: c.findings[:3] for name, c in found.items() if c.findings} == {}
    assert found["direct access"].status == "passed"
    assert "links" in found["direct access"].not_tested


def test_an_mcp_server_that_hints_at_hidden_items_is_caught():
    found = {c.name: c for c in run_suite(lambda: mcp_target(hint=True), 3, "tiny", ["side channels"],
                                          effort=0.1, org=org())}
    assert found["side channels"].status == "failed"


def test_without_a_backing_target_changes_are_not_tested():
    loaded = product()
    loaded.load(org())

    def make():
        return McpTarget(lambda who: server_for(loaded, who), McpTools(fetch="read_source"))

    found = {c.name: c for c in run_suite(make, 3, "tiny", ["direct access", "revocation", "failures"],
                                          effort=0.1, org=org())}
    assert found["direct access"].status == "passed"
    assert found["revocation"].status == found["failures"].status == "not tested"


def test_admin_rules_reach_the_store():
    target = product()
    target.exclude(AdminRules(excluded_sources=frozenset({"slack"})))
    target.load(org())
    everyone = [replace(p) for p in org().people]
    assert all("slack" not in target.sync_status(p) for p in everyone)
