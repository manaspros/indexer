import ast
import json
import logging
import socket
import threading
import time
from pathlib import Path
from typing import get_args

import anyio
import httpx
import pytest
import uvicorn
from mcp import Client
from server_fakes import FakeSearcher, FakeStore, item

from indexer import connectors
from indexer.auth import AgentTokens
from indexer.config import Config, ConfigError
from indexer.server import Kind, RateLimit, build_server, http_app, token_session

STATIC = {"search_context", "read_source"}


@pytest.fixture
def config(tmp_path):
    return Config(tmp_path, server_id="server-a")


@pytest.fixture
def store():
    return make_store()


def make_store():
    return FakeStore({"slack:channel:payments": ["asha", "ben"], "github:repo:billing": ["asha"]},
                     [item("slack:msg:1", "slack:channel:payments", "retry storm"),
                      item("github:pr:3", "github:repo:billing", "retry fix ZEBRA")])


@pytest.fixture
def tokens(config):
    return AgentTokens(config.db_path, config.server_id)


def local(config, store, tokens, token, **kwargs):
    return build_server(config, store, FakeSearcher(store), token_session(tokens, lambda: token), **kwargs)


def run(server, work):
    async def main():
        async with Client(server) as client:
            return await work(client)
    return anyio.run(main)


def call(server, tool, arguments):
    return run(server, lambda client: client.call_tool(tool, arguments))


# The tools as published

def test_two_read_only_tools_by_default_and_four_behind_the_switch(config, store, tokens):
    listed = run(local(config, store, tokens, "x"), lambda c: c.list_tools()).tools
    assert {t.name for t in listed} == STATIC
    config.extra_tools = True
    listed = run(local(config, store, tokens, "x"), lambda c: c.list_tools()).tools
    assert {t.name for t in listed} == STATIC | {"get_entity", "get_history"}
    for tool in listed:
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.output_schema["type"] == "object"
        assert tool.description


def test_descriptions_do_not_depend_on_content_or_caller(config, store, tokens):
    def published(server):
        async def work(client):
            tools = (await client.list_tools()).tools
            return json.dumps([t.model_dump(mode="json") for t in tools]), client.instructions
        return run(server, work)
    _, token = tokens.issue("asha", "a")
    assert published(local(config, store, tokens, token)) == published(
        local(config, FakeStore({}), tokens, "none"))


# Calls

def test_a_call_returns_structured_evidence(config, store, tokens):
    _, token = tokens.issue("asha", "a")
    result = call(local(config, store, tokens, token), "search_context", {"queries": ["retry"]})
    assert not result.is_error
    assert [r["ref"] for r in result.structured_content["results"]] == ["slack:msg:1", "github:pr:3"]
    assert json.loads(result.content[0].text) == result.structured_content


def test_failures_reach_the_agent_with_a_way_forward(config, store, tokens):
    _, token = tokens.issue("asha", "a")
    server = local(config, store, tokens, token)
    result = call(server, "search_context", {"queries": ["x"], "after": "1 Sept"})
    assert result.is_error and "YYYY-MM-DD" in result.content[0].text
    for bad in ({"queries": ["a"] * 4}, {"queries": ["x"], "limit": 1000}, {"queries": ["x"], "offset": -1},
                {"queries": ["x" * 2000]}, {"queries": ["x"], "sources": ["hr-system"]}):
        assert call(server, "search_context", bad).is_error


def test_kinds_are_exactly_what_the_connectors_produce():
    def kinds(node):
        if isinstance(node, ast.IfExp):
            return kinds(node.body) | kinds(node.orelse)
        return {node.value} if isinstance(node, ast.Constant) else set()
    produced = set()
    for path in Path(connectors.__path__[0]).glob("*.py"):
        for call in ast.walk(ast.parse(path.read_text("utf-8"))):
            if not isinstance(call, ast.Call):
                continue
            if getattr(call.func, "attr", getattr(call.func, "id", "")) not in ("Item", "_item"):
                continue
            named = [k.value for k in call.keywords if k.arg == "kind"]
            produced |= set().union(*map(kinds, named or call.args[3:4]))
    assert produced == set(get_args(Kind))


def test_a_crash_tells_the_agent_and_the_log_nothing_private(config, store, tokens, caplog):
    _, token = tokens.issue("asha", "a")
    server = local(config, store, tokens, token)

    def crash(caller):
        raise RuntimeError("secret channel #layoffs")
    store.resolve_scope = crash
    with caplog.at_level(logging.INFO):
        result = call(server, "search_context", {"queries": ["my private question"]})
    assert result.is_error
    assert "layoffs" not in result.content[0].text + caplog.text
    assert "my private question" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_log_holds_ids_but_no_text(config, store, tokens, caplog):
    agent, token = tokens.issue("asha", "a")
    with caplog.at_level(logging.INFO):
        call(local(config, store, tokens, token), "search_context", {"queries": ["zebra"]})
    assert agent.id in caplog.text
    assert "zebra" not in caplog.text.lower() and token not in caplog.text


def test_local_mode_checks_the_token_on_every_call(config, store, tokens):
    agent, token = tokens.issue("asha", "a")
    server = local(config, store, tokens, token)

    async def work(client):
        before = await client.call_tool("search_context", {"queries": ["retry"]})
        tokens.revoke(agent.id)
        return before, await client.call_tool("search_context", {"queries": ["retry"]})
    before, after = run(server, work)
    assert not before.is_error
    assert after.is_error and "retry storm" not in after.content[0].text


def test_a_session_can_be_limited_to_some_sources(config, store, tokens):
    _, token = tokens.issue("asha", "a")
    server = build_server(config, store, FakeSearcher(store),
                          token_session(tokens, lambda: token, only=frozenset({"slack"})))
    result = call(server, "search_context", {"queries": ["retry"]})
    assert [r["ref"] for r in result.structured_content["results"]] == ["slack:msg:1"]


def test_rate_limit_is_per_agent_and_recovers():
    now = [0.0]
    limit = RateLimit(2, clock=lambda: now[0])
    assert [limit.wait("a"), limit.wait("a")] == [0, 0]
    assert 0 < limit.wait("a") <= 60
    assert limit.wait("b") == 0
    now[0] = 61
    assert limit.wait("a") == 0


def test_calls_over_the_limit_are_refused(config, store, tokens):
    config.calls_per_minute = 1
    _, token = tokens.issue("asha", "a")
    server = local(config, store, tokens, token)

    async def work(client):
        return [await client.call_tool("search_context", {"queries": ["retry"]}) for _ in range(2)]
    first, second = run(server, work)
    assert not first.is_error
    assert second.is_error and "seconds" in second.content[0].text


# HTTP

@pytest.fixture(scope="module")
def http():
    with httpx.Client(verify=False, trust_env=False, timeout=30) as client:
        yield client


@pytest.fixture(scope="module")
def running(tmp_path_factory):
    """The real app on a real local port."""
    config, store = Config(tmp_path_factory.mktemp("web"), server_id="server-a"), make_store()
    tokens = AgentTokens(config.db_path, config.server_id)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        config.port = probe.getsockname()[1]
    app = http_app(config, store, FakeSearcher(store), tokens)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=config.port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield f"http://127.0.0.1:{config.port}/mcp", tokens
    server.should_exit = True
    thread.join(10)


def over_http(url, token, tool, arguments):
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    async def main():
        headers = {"Authorization": f"Bearer {token}"}
        async with create_mcp_http_client(headers=headers) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                return await client.call_tool(tool, arguments)
    return anyio.run(main)


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


def test_http_serves_each_person_their_own_view(running):
    web, tokens = running
    _, asha = tokens.issue("asha", "a")
    _, ben = tokens.issue("ben", "b")
    for token, expected in ((asha, ["slack:msg:1", "github:pr:3"]), (ben, ["slack:msg:1"])):
        result = over_http(web, token, "search_context", {"queries": ["retry"]})
        assert [r["ref"] for r in result.structured_content["results"]] == expected


def test_http_result_ids_do_not_cross_people(running):
    web, tokens = running
    _, asha = tokens.issue("asha", "a")
    _, ben = tokens.issue("ben", "b")
    mine = over_http(web, asha, "search_context", {"queries": ["retry"]}).structured_content["result_id"]
    arguments = {"queries": ["retry"], "within": mine}
    assert not over_http(web, asha, "search_context", arguments).is_error
    assert over_http(web, ben, "search_context", arguments).is_error


def test_http_refuses_missing_foreign_revoked_and_query_string_tokens(running, http):
    web, tokens = running
    agent, revoked = tokens.issue("asha", "a")
    _, good = tokens.issue("asha", "b")
    tokens.revoke(agent.id)
    bodies = set()
    for headers in ({}, {"Authorization": "Bearer ghp_from_another_service"},
                    {"Authorization": f"Bearer {revoked}"}, {"Authorization": f"Basic {good}"}):
        reply = http.post(web, json=LIST, headers=ACCEPT | headers)
        assert reply.status_code == 401
        assert reply.headers["www-authenticate"].startswith("Bearer")
        bodies.add(reply.text)
    assert len(bodies) == 1
    assert http.post(f"{web}?access_token={good}", json=LIST, headers=ACCEPT).status_code == 401


def test_http_refuses_other_hosts_and_websites(running, http):
    web, tokens = running
    _, token = tokens.issue("asha", "a")
    headers = ACCEPT | {"Authorization": f"Bearer {token}"}
    assert http.post(web, json=LIST, headers=headers | {"Host": "evil.example"}).status_code == 421
    assert http.post(web, json=LIST, headers=headers | {"Origin": "https://evil.example"}).status_code == 403


def test_serving_beyond_this_machine_needs_https(config, store, tokens):
    config.host = "0.0.0.0"
    for url in ("", "http://context.example"):
        config.public_url = url
        with pytest.raises(ConfigError, match="https"):
            http_app(config, store, FakeSearcher(store), tokens)
    config.public_url = "https://context.example"
    http_app(config, store, FakeSearcher(store), tokens)
    config.host, config.public_url = "::1", ""
    http_app(config, store, FakeSearcher(store), tokens)




def test_agents_are_told_to_leave_the_number_of_results_alone(config, store, tokens):
    listed = run(local(config, store, tokens, "x"), lambda c: c.list_tools()).tools
    limit = next(t for t in listed if t.name == "search_context").input_schema["properties"]["limit"]
    assert (limit["default"], limit["maximum"]) == (20, 40)
    assert "Leave this out" in limit["description"]


def test_passage_settings_reach_the_reply(config, store, tokens):
    config.long_passages, config.short_passage_chars = 0, 200
    store.all["slack:msg:L"] = item("slack:msg:L", "slack:channel:payments", "needle and more words " * 60)
    _, token = tokens.issue("ben", "a")
    result = call(local(config, store, tokens, token), "search_context", {"queries": ["needle"]})
    assert 100 < len(result.structured_content["results"][0]["text"]) <= 200
