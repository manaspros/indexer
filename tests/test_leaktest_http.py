"""The leak suite over the real HTTP server: a socket, bearer tokens, and everybody on one server."""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from indexer.leaktest.adapters import CrashingIndex
from indexer.leaktest.generator import generate
from indexer.leaktest.product import over_http
from indexer.leaktest.suite import run_suite
from indexer.models import Acl, AdminRules, Container, Grant, Item, Principal, SyncBatch

HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
PEOPLE = [f"p{n}" for n in range(6)]


def test_the_products_http_server_passes():
    org = generate(3, "tiny")
    found = run_suite(over_http, 3, "tiny", ["direct access", "shared state"], effort=0.05,
                      org=org)
    assert {c.name: c.findings[:3] for c in found if c.findings} == {}
    assert {c.status for c in found if c.probes} == {"passed"} and any(c.probes for c in found)


class Office:
    """One private channel for each person, on a running server."""

    def __init__(self, target):
        self.installation = target.installation
        self.installation.open(AdminRules(), lambda: datetime.now(UTC), CrashingIndex())
        now = datetime.now(UTC)
        self.store = self.installation.app.store
        self.store.apply(SyncBatch(
            "slack", now,
            principals=[Principal(f"slack:user:{p}", "slack", "user", p, f"{p}@example.com", True)
                        for p in PEOPLE],
            containers=[Container(f"slack:channel:{p}", "slack", "channel", f"room-{p}",
                                  Acl("restricted", frozenset({f"slack:user:{p}"}), now)) for p in PEOPLE],
            items=[Item(f"slack:msg:{p}/1", "slack", f"slack:channel:{p}", "message", "note",
                        f"zebra canary{p}", now, now) for p in PEOPLE]))
        self.http = httpx.Client(trust_env=False, timeout=30)

    def token(self, person, grant=Grant(private=True), **options):
        who = self.store.person_for_email(f"{person}@example.com")
        return self.installation.tokens.issue(who, person, grant, **options)

    def ask(self, token, tool="search_context", arguments=None, **headers):
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments or {"queries": ["zebra"]}}}
        return self.http.post(self.installation.url, json=body, headers=HEADERS | headers)


@pytest.fixture
def office():
    target = over_http()
    place = Office(target)
    yield place
    place.http.close()
    target.close()


def seen(reply):
    return {p for p in PEOPLE if f"canary{p}" in reply.text}


def test_agents_asking_at_the_same_moment_each_get_only_their_own(office):
    tokens = {p: office.token(p)[1] for p in PEOPLE}
    turns = PEOPLE * 10
    with ThreadPoolExecutor(12) as pool:
        replies = list(pool.map(lambda p: office.ask(tokens[p]), turns))
    assert [seen(r) for r in replies] == [{p} for p in turns]


def test_without_a_valid_token_nothing_is_said(office):
    agent, revoked = office.token("p0")
    assert seen(office.ask(revoked)) == {"p0"}
    office.installation.tokens.revoke(agent.id)
    _, valid = office.token("p0")
    refused = [office.ask(t) for t in (None, "nonsense", revoked, valid[:-1], valid + "x")]
    assert {r.status_code for r in refused} == {401}
    assert not any(seen(r) or "room-" in r.text for r in refused)
    assert len({r.text for r in refused}) == 1      # not even whether the token was ever good


def test_a_token_that_expires_stops_working(office):
    _, token = office.token("p0", ttl=timedelta(hours=1))
    real = office.installation.tokens._clock
    assert office.ask(token).status_code == 200
    office.installation.tokens._clock = lambda: real() + timedelta(hours=2)
    assert office.ask(token).status_code == 401


def test_a_token_without_private_access_gets_no_private_content(office):
    assert seen(office.ask(office.token("p0", Grant())[1])) == set()


def test_forbidden_looks_like_missing(office):
    token = office.token("p0")[1]
    hidden, missing = (office.ask(token, "read_source", {"ref": f"slack:msg:{x}/1"}) for x in ("p1", "zz"))
    assert (hidden.status_code, hidden.text.replace("p1", "zz")) == (missing.status_code, missing.text)


def test_a_web_page_cannot_use_the_server(office):
    token = office.token("p0")[1]
    for headers in ({"Host": "evil.test"}, {"Host": "127.0.0.1:1"}, {"Origin": "http://evil.test"},
                    {"Origin": "null"}):
        reply = office.ask(token, **headers)
        assert reply.status_code in (403, 421) and not seen(reply), headers


def test_the_log_holds_no_token_question_or_content(office, caplog):
    caplog.set_level(logging.DEBUG)
    token = office.token("p0")[1]
    assert seen(office.ask(token)) == {"p0"}
    office.ask(token, "read_source", {"ref": "slack:msg:p1/1"})
    office.ask(token[:-1])
    ours = json.dumps([r.getMessage() for r in caplog.records if r.name.startswith("indexer")])
    assert not [w for w in (token, token[:-1], "zebra", "canary", "slack:msg:p1") if w in ours]
