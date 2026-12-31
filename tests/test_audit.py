"""The audit log: who searched and read what. Real MCP, HTTP and browser calls on invented data."""
import json
import logging
import socket
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import anyio
import httpx
import pytest
import uvicorn
from mcp import Client
from server_fakes import FakeSearcher, FakeStore, item
from test_server import over_http

from indexer import audit, cli
from indexer.auth import AgentTokens
from indexer.config import Config, ConfigError, readable_by_others, restrict
from indexer.server import build_server, http_app, token_session

BODY = "retry storm SECRETBODY"
ORIGIN = {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}


@pytest.fixture
def config(tmp_path):
    config = Config(tmp_path, server_id="audit-test")
    config.web_enabled = True
    return config


@pytest.fixture
def store():
    return FakeStore({"slack:channel:payments": ["asha", "ben"]},
                     [item("slack:msg:1", "slack:channel:payments", BODY)])


@pytest.fixture
def tokens(config):
    return AgentTokens(config.db_path, config.server_id)


def mcp(config, store, tokens, token, *calls):
    server = build_server(config, store, FakeSearcher(store), token_session(tokens, lambda: token))

    async def main():
        async with Client(server) as client:
            return [await client.call_tool(tool, arguments) for tool, arguments in calls]
    return anyio.run(main)


def web(app, *requests):
    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return [await client.post(path, headers=ORIGIN, json=body) for path, body in requests]
    return anyio.run(main)


def stale(app, path, body, cookie="no-such-session"):
    async def main():
        transport = httpx.ASGITransport(app=app)
        headers = ORIGIN | ({"Cookie": f"indexer_session={cookie}"} if cookie else {})
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post(path, headers=headers, json=body)
    return anyio.run(main)


def written(config):
    """Every byte of the audit file."""
    return (config.home / "audit.db").read_bytes()


SEARCH = ("search_context", {"queries": ["retry"], "exact": ["storm"], "reason": "not recorded"})
READ = ("read_source", {"ref": "slack:msg:1"})


def test_searches_and_reads_over_mcp_are_recorded(config, store, tokens):
    agent, token = tokens.issue("asha", "a")
    before = datetime.now(UTC).replace(microsecond=0)
    mcp(config, store, tokens, token, SEARCH, READ, ("read_source", {"ref": "slack:msg:404"}))
    search, read, unknown = audit.read(config)
    assert before <= datetime.fromisoformat(search["time"]) <= datetime.now(UTC)
    assert search["time"].endswith("Z")
    assert (search["agent"], search["person"], search["tool"]) == (agent.id, "asha", "search_context")
    assert search["asked"] == {"queries": ["retry"], "exact": ["storm"]}
    assert search["returned"] == ["slack:msg:1"] and search["outcome"] == "ok"
    assert read["asked"] == {"ref": "slack:msg:1"} and read["returned"] == ["slack:msg:1"]
    assert unknown["outcome"] == "refused" and unknown["returned"] == []
    for never in (BODY, "SECRETBODY", token, "Title of", "not recorded"):
        assert never.encode() not in written(config)


def test_a_call_with_no_valid_token_is_recorded_without_it(config, store, tokens):
    mcp(config, store, tokens, "idx_not_a_real_token_at_all", SEARCH)
    (row,) = audit.read(config)
    assert (row["agent"], row["person"], row["tool"], row["outcome"]) == (None, None, "search_context",
                                                                          "refused")
    assert row["asked"] is None and b"idx_not_a_real" not in written(config)


def test_calls_over_the_rate_limit_are_recorded_as_refused(config, store, tokens):
    config.calls_per_minute = 1
    _, token = tokens.issue("asha", "a")
    mcp(config, store, tokens, token, READ, READ)
    assert [r["outcome"] for r in audit.read(config)] == ["ok", "refused"]


def test_http_calls_and_refused_tokens_are_recorded(config, store, tokens):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        config.port = probe.getsockname()[1]
    app = http_app(config, store, FakeSearcher(store), tokens)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=config.port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        url = f"http://127.0.0.1:{config.port}/mcp"
        agent, token = tokens.issue("asha", "a")
        over_http(url, token, *SEARCH)
        with httpx.Client(trust_env=False) as client:
            refused = client.post(url, headers={"Authorization": "Bearer idx_wrong_token_here"}, json={})
        assert refused.status_code == 401
    finally:
        server.should_exit = True
        thread.join(10)
    search, sign_in = audit.read(config)
    assert (search["agent"], search["tool"], search["outcome"]) == (agent.id, "search_context", "ok")
    assert (sign_in["tool"], sign_in["outcome"], sign_in["agent"]) == ("sign_in", "refused", None)
    assert b"idx_wrong" not in written(config) and token.encode() not in written(config)


def test_the_browser_page_is_recorded(config, store, tokens):
    app = http_app(config, store, FakeSearcher(store), tokens)
    agent, token = tokens.issue("asha", "web")
    web(app, ("/api/login", {"token": "idx_bad_browser_token"}))
    stale(app, "/api/search", {"queries": ["nobody"]})
    web_responses = web(app, ("/api/login", {"token": token}))
    cookie = web_responses[0].cookies["indexer_session"]

    async def signed_in():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                     cookies={"indexer_session": cookie}) as client:
            await client.post("/api/search", headers=ORIGIN, json={"queries": ["retry"]})
            await client.post("/api/read", headers=ORIGIN, json={"ref": "slack:msg:1", "thread": True})
            await client.post("/api/search", headers=ORIGIN, json={"queries": "not a list"})
    anyio.run(signed_in)

    login, no_session, search, read, bad = audit.read(config)
    assert (login["tool"], login["outcome"], login["agent"]) == ("sign_in", "refused", None)
    assert (no_session["tool"], no_session["outcome"], no_session["asked"]) == (
        "search_context", "refused", None)
    assert (search["agent"], search["person"], search["returned"]) == (agent.id, "asha", ["slack:msg:1"])
    assert read["tool"] == "read_source" and read["asked"] == {"ref": "slack:msg:1"}
    assert read["returned"] == ["slack:msg:1"]
    assert bad["outcome"] == "refused"
    assert token.encode() not in written(config) and b"idx_bad" not in written(config)


def test_ask_and_the_reads_it_makes_are_recorded(config, store, tokens, monkeypatch):
    import indexer.web_ask as provider

    config.web_send_company_text = True
    config.web_llm_provider, config.web_llm_model = "openai-compatible", "m"
    config.web_llm_base_url = "https://fake.invalid/chat"
    replies = [{"tool_calls": [{"function": {"name": "search_context",
                                             "arguments": json.dumps({"queries": ["storm"]})}}]},
               {"tool_calls": [{"function": {"name": "read_source",
                                             "arguments": json.dumps({"ref": "slack:msg:1"})}}]},
               {"content": "ANSWERTEXT"}]

    class FakeClient:
        timeout = None

        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            message = replies.pop(0)
            return SimpleNamespace(is_success=True, json=lambda: {"choices": [{"message": message}]})

    monkeypatch.setenv("INDEXER_LLM_API_KEY", "fake-company-key")
    monkeypatch.setattr(provider, "httpx",
                        SimpleNamespace(AsyncClient=FakeClient, Timeout=httpx.Timeout))
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "web")

    async def main():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            await client.post("/api/login", headers=ORIGIN, json={"token": token})
            return await client.post("/api/ask", headers=ORIGIN, json={"question": "what storm?"})
    assert anyio.run(main).status_code == 200

    search, read, ask = audit.read(config)
    assert search["tool"] == "search_context" and search["asked"] == {"queries": ["storm"]}
    assert read["tool"] == "read_source" and read["asked"] == {"ref": "slack:msg:1"}
    assert ask["tool"] == "ask" and ask["asked"] == {"question": "what storm?"}
    assert ask["returned"] == ["slack:msg:1"] and ask["outcome"] == "ok"
    for never in (b"ANSWERTEXT", b"SECRETBODY", b"fake-company-key", token.encode()):
        assert never not in written(config)


def test_it_can_be_turned_off(config, store, tokens):
    config.audit_log = False
    _, token = tokens.issue("asha", "a")
    assert not mcp(config, store, tokens, token, SEARCH)[0].is_error
    mcp(config, store, tokens, "idx_bad", SEARCH)
    assert not (config.home / "audit.db").exists()


def test_query_text_can_be_left_out(config, store, tokens):
    config.audit_queries = False
    _, token = tokens.issue("asha", "a")
    mcp(config, store, tokens, token, SEARCH, READ)
    search, read = audit.read(config)
    assert search["asked"] is None and search["returned"] == ["slack:msg:1"]
    assert read["asked"] == {"ref": "slack:msg:1"}
    assert b"retry" not in written(config)


def test_pasted_keys_are_blanked_and_long_text_is_cut(config, store, tokens):
    _, token = tokens.issue("asha", "a")
    keys = [token, "ghp_" + "a1" * 18, "xoxb-1234567890-abcdefghij", "sk-ant-api03-abcdefghijklmnop",
            "lin_api_abcdefghijklmnop"]
    mcp(config, store, tokens, token, ("search_context", {"queries": [f"why {keys[0]}", keys[1]],
                                                          "exact": keys[2:]}),
        ("search_context", {"queries": ["risk-assessment " + "x" * 480]}))
    first, second = audit.read(config)
    for key in keys:
        assert key.encode() not in written(config)
    assert first["asked"]["queries"][0] == "why [removed]"
    assert second["asked"]["queries"][0].startswith("risk-assessment x")


def test_old_records_are_deleted(config, store, tokens):
    _, token = tokens.issue("asha", "a")
    mcp(config, store, tokens, token, READ)

    def age(days):
        with closing(sqlite3.connect(config.home / "audit.db")) as db, db:
            db.execute("UPDATE audit SET at = ?", (time.time() - days * 86400,))
    age(91)
    mcp(config, store, tokens, token, SEARCH)       # writing purges
    assert [r["tool"] for r in audit.read(config)] == ["search_context"]
    age(2)
    config.audit_days = 1
    assert audit.read(config) == []                 # and so does reading
    with closing(sqlite3.connect(config.home / "audit.db")) as db:
        assert db.execute("SELECT count(*) FROM audit").fetchone()[0] == 0


def test_a_failed_write_is_logged_and_the_call_still_answers(config, store, tokens, caplog):
    (config.home / "audit.db").mkdir()              # cannot be opened as a file
    _, token = tokens.issue("asha", "a")
    with caplog.at_level(logging.ERROR, "indexer.audit"):
        (result,) = mcp(config, store, tokens, token, SEARCH)
        mcp(config, store, tokens, "idx_bad", SEARCH)
    assert [r["ref"] for r in result.structured_content["results"]] == ["slack:msg:1"]
    assert "audit" in caplog.text
    for never in ("retry", "storm", token):
        assert never not in caplog.text


def test_the_file_is_for_its_owner_only(config, store, tokens):
    restrict(config.home)                           # as `indexer init` does, and the index relies on
    _, token = tokens.issue("asha", "a")
    mcp(config, store, tokens, token, READ)
    assert not readable_by_others(config.home / "audit.db")


def test_it_records_when_a_client_starts_the_server_with_few_variables(config, monkeypatch):
    restrict(config.home)
    monkeypatch.delenv("USERDOMAIN", raising=False)     # MCP clients do not pass it on
    audit.Audit(config).refused("sign_in")
    assert len(audit.read(config)) == 1


def test_refused_sign_ins_cannot_fill_the_disk(config):
    log = audit.Audit(config)
    for _ in range(500):
        log.refused("sign_in")
    assert len(audit.read(config)) == audit.REFUSALS_A_MINUTE


@pytest.mark.parametrize("path, tool", [("/api/ask", "ask"), ("/api/search", "search_context")])
def test_an_ended_browser_session_is_recorded_and_no_session_is_not(config, store, tokens, path, tool):
    app = http_app(config, store, FakeSearcher(store), tokens)
    assert stale(app, path, {}, cookie=None).status_code == 401
    assert audit.read(config) == []
    assert stale(app, path, {}).status_code == 401
    assert [(r["tool"], r["outcome"]) for r in audit.read(config)] == [(tool, "refused")]


def test_web_refusals_cannot_hide_refused_sign_ins(config):
    log = audit.Audit(config)
    for _ in range(500):
        log.refused("ask")
    log.refused("sign_in")
    records = audit.read(config)
    assert len(records) == audit.REFUSALS_A_MINUTE + 1 and records[-1]["tool"] == "sign_in"


def test_calls_over_the_rate_limit_cannot_fill_the_disk(config, store, tokens):
    config.calls_per_minute = 1
    _, token = tokens.issue("asha", "a")
    mcp(config, store, tokens, token, *[READ] * (audit.REFUSALS_A_MINUTE + 20))
    assert len(audit.read(config)) == 1 + audit.REFUSALS_A_MINUTE


def test_many_writers_at_once_lose_nothing(config, caplog):
    log = audit.Audit(config)

    def write():
        for _ in range(50):
            log.record("search_context", "agent", "person", {"queries": ["x"]}, None, "ok")

    writers = [threading.Thread(target=write) for _ in range(32)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    assert len(audit.read(config)) == 32 * 50 and not caplog.records


def test_the_event_loop_does_not_wait_for_a_write(config, store, tokens, monkeypatch):
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "web")
    cookie = web(app, ("/api/login", {"token": token}))[0].cookies["indexer_session"]
    writers, real = [], audit._open

    def spy(config):
        writers.append(threading.get_ident())
        return real(config)

    monkeypatch.setattr(audit, "_open", spy)

    async def main():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            await client.post("/api/login", headers=ORIGIN, json={"token": "idx_bad"})
            for path in ("/api/search", "/api/ask"):
                await client.post(path, headers=ORIGIN | {"Cookie": "indexer_session=old"}, json={})
            client.cookies.set("indexer_session", cookie)
            await client.post("/api/ask", headers=ORIGIN, json={"question": "what storm?"})
        return threading.get_ident()

    loop = anyio.run(main)
    assert len(writers) == 4 and loop not in writers


def test_without_query_text_only_a_ref_that_was_returned_is_kept(config, store, tokens):
    config.audit_queries = False
    _, token = tokens.issue("asha", "a")
    mcp(config, store, tokens, token, ("read_source", {"ref": "a quoted private sentence"}), READ)
    unknown, read = audit.read(config)
    assert unknown["asked"] is None and read["asked"] == {"ref": "slack:msg:1"}
    assert b"private sentence" not in written(config)


@pytest.mark.parametrize("before", ["a%20", "Bearer%20", "line\\n", "token", "%3D"])
def test_a_key_right_after_other_text_is_blanked(config, before):
    key = "ghp_" + "Z9" * 18
    audit.Audit(config).record("search_context", "a", "p", {"queries": [before + key]}, None, "ok")
    assert audit.read(config)[0]["asked"]["queries"] == [before + "[removed]"]


@pytest.mark.parametrize("key", ["AIza" + "Sy3_-" * 7, "gsk_" + "aB3" * 17])
def test_google_and_groq_keys_are_blanked(config, key):
    audit.Audit(config).record("search_context", "a", "p", {"queries": [f"why {key}"]}, None, "ok")
    assert audit.read(config)[0]["asked"]["queries"] == ["why [removed]"]


def test_settings(tmp_path):
    config = Config(tmp_path, server_id="x")
    assert (config.audit_log, config.audit_days, config.audit_queries) == (True, 90, True)
    config.audit_days = 0
    with pytest.raises(ConfigError, match="audit_days"):
        config.save()


def test_neither_agents_nor_the_browser_can_read_it(config, store, tokens):
    app = http_app(config, store, FakeSearcher(store), tokens)
    assert not [r.path for r in app.router.routes if "audit" in r.path]
    server = build_server(config, store, FakeSearcher(store), token_session(tokens, lambda: None))

    async def main():
        async with Client(server) as client:
            return await client.list_tools()
    assert not [t for t in anyio.run(main).tools if "audit" in t.name]


# The command

@pytest.fixture
def recorded(tmp_path, capsys):
    home = tmp_path / "home"
    assert cli.main(["--home", str(home), "init"]) == 0
    config = Config.load(home)
    log = audit.Audit(config)
    for agent, person, query in (("agent_1", "person_a", "one"), ("agent_2", "person_b", "two\x1b[2J"),
                                 ("agent_1", "person_a", "three")):
        log.record("search_context", agent, person, {"queries": [query]},
                   {"results": [{"ref": "slack:msg:1"}]}, "ok")
    with closing(sqlite3.connect(home / "audit.db")) as db, db:
        db.execute("UPDATE audit SET at = at - 3 * 86400 WHERE id = 1")
    capsys.readouterr()

    def run(*argv):
        assert cli.main(["--home", str(home), "audit", *argv]) == 0
        return capsys.readouterr().out
    return run


def queries(out):
    return [r["asked"]["queries"][0][:5] for r in json.loads(out)]


def test_the_command_filters_and_exports(recorded):
    assert queries(recorded("--json")) == ["one", "two\x1b[", "three"]
    assert queries(recorded("--json", "--person", "person_a")) == ["one", "three"]
    assert queries(recorded("--json", "--agent", "agent_2")) == ["two\x1b["]
    since = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    assert queries(recorded("--json", "--since", since)) == ["two\x1b[", "three"]
    assert queries(recorded("--json", "--limit", "1")) == ["three"]
    out = recorded()
    assert len(out.splitlines()) == 3 and "agent=agent_1" in out and "slack:msg:1" in out
    assert "\x1b" not in out


def test_the_command_refuses_a_bad_date(tmp_path, capsys):
    home = tmp_path / "home"
    cli.main(["--home", str(home), "init"])
    assert cli.main(["--home", str(home), "audit"]) == 0
    assert "No records" in capsys.readouterr().out
    assert cli.main(["--home", str(home), "audit", "--since", "yesterday"]) == 1
    assert "YYYY-MM-DD" in capsys.readouterr().err
