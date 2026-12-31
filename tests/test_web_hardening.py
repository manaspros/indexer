from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from server_fakes import FakeSearcher, FakeStore, item

from indexer.auth import AgentTokens
from indexer.config import Config
from indexer.server import http_app
from indexer.tools import ContextTools


@pytest.fixture
def setup_web(tmp_path):
    config = Config(
        tmp_path,
        server_id="hardening",
        web_enabled=True,
        web_send_company_text=True,
        web_llm_provider="openai-compatible",
        web_llm_base_url="https://llm.example/chat",
        web_llm_model="fake",
        calls_per_minute=10000,
    )
    store = FakeStore(
        {"slack:channel:payments": ["asha", "ben"]},
        [item("slack:msg:1", "slack:channel:payments", "retry storm")],
    )
    tokens = AgentTokens(config.db_path, config.server_id)
    app = http_app(config, store, FakeSearcher(store), tokens)
    return config, store, tokens, app


async def request(app, method, path, *, cookie=None, body=None, headers=None, content=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        request_headers = {"Host": "127.0.0.1:8765"} | (headers or {})
        if method == "POST":
            request_headers.setdefault("Origin", "http://127.0.0.1:8765")
        if cookie:
            request_headers["Cookie"] = f"indexer_session={cookie}"
        kwargs = {"json": body} if content is None else {"content": content}
        return await client.request(method, path, headers=request_headers, **kwargs)


def fake_provider(monkeypatch, responses, on_post=None):
    import indexer.web_ask as provider_module

    calls = []

    class FakeResponse:
        is_success = True

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class FakeClient:
        timeout = None

        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            if on_post:
                on_post(len(calls))
            result = responses[min(len(calls) - 1, len(responses) - 1)]
            if asyncio.iscoroutine(result):
                result = await result
            return FakeResponse(result)

    monkeypatch.setenv("INDEXER_LLM_API_KEY", "fake-company-secret")
    monkeypatch.setattr(
        provider_module, "httpx", SimpleNamespace(AsyncClient=FakeClient, Timeout=httpx.Timeout)
    )
    return calls


@pytest.mark.anyio
async def test_private_view_never_survives_signout_or_signin(setup_web):
    _, _, tokens, app = setup_web
    page = await request(app, "GET", "/")
    script = await request(app, "GET", "/assets/app.js")
    assert "Cache-Control" in page.headers
    assert "clearPage" in script.text
    assert "401" in script.text
    assert "authEpoch" in script.text and "epoch!==authEpoch" in script.text
    assert "innerHTML" not in script.text
    assert 'id="personal-key-row" hidden' in page.text


@pytest.mark.anyio
async def test_bad_origin_is_rejected_for_authenticated_search_and_read(setup_web):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token})
    cookie = login.cookies.get("indexer_session")
    for path, body in (("/api/search", {"queries": ["retry"]}), ("/api/read", {"ref": "slack:msg:1"})):
        response = await request(
            app, "POST", path, cookie=cookie, body=body, headers={"Origin": "https://attacker.example"}
        )
        assert response.status_code == 403
        response = await request(app, "POST", path, cookie=cookie, body=body, headers={"Origin": "null"})
        assert response.status_code == 403


@pytest.mark.anyio
async def test_web_token_does_not_widen_private_grant(tmp_path):
    from indexer.models import Grant

    config = Config(tmp_path, server_id="grant-hardening", web_enabled=True)
    private_container = "slack:channel:private"
    store = FakeStore(
        {private_container: ["asha"]},
        [item("slack:msg:private", private_container, "secret invoice")],
        private=[private_container],
    )
    tokens = AgentTokens(config.db_path, config.server_id)
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, narrow = tokens.issue("asha", "narrow", Grant(private=False))
    _, broad = tokens.issue("asha", "broad", Grant(private=True))
    results = []
    for token in (narrow, broad):
        cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get(
            "indexer_session"
        )
        response = await request(
            app, "POST", "/api/search", cookie=cookie, body={"queries": ["secret invoice"]}
        )
        results.append([row["ref"] for row in response.json()["results"]])
    assert results == [[], ["slack:msg:private"]]


@pytest.mark.anyio
async def test_malformed_and_oversized_login_bodies_are_bounded(setup_web):
    _, _, _, app = setup_web
    for payload in (b"", b"not json", b'{"token":"idx_\\ud800"}', b"[" * 2000):
        response = await request(app, "POST", "/api/login", content=payload)
        assert response.status_code == 400
    huge = await request(app, "POST", "/api/login", content=b" " * 100_000)
    assert huge.status_code == 413


@pytest.mark.anyio
async def test_revoke_during_provider_call_stops_before_tool_and_answer(setup_web, monkeypatch):
    _, _, tokens, app = setup_web
    agent, token = tokens.issue(
        "asha", "browser", grant=__import__("indexer.models", fromlist=["Grant"]).Grant(private=True)
    )
    login = await request(app, "POST", "/api/login", body={"token": token})
    cookie = login.cookies.get("indexer_session")
    tool_call = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {"function": {"name": "search_context", "arguments": '{"queries":["billing"]}'}}
                    ]
                }
            }
        ]
    }
    calls = fake_provider(monkeypatch, [tool_call], lambda _n: tokens.revoke(agent.id))
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "secret question"})
    assert response.status_code == 401
    assert len(calls) == 1


@pytest.mark.anyio
async def test_provider_tool_calls_are_capped_and_bad_answers_not_logged(setup_web, monkeypatch, caplog):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token})
    cookie = login.cookies.get("indexer_session")
    many = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {"function": {"name": "search_context", "arguments": '{"queries":["retry"]}'}}
                        for _ in range(3000)
                    ]
                }
            }
        ]
    }
    calls = fake_provider(monkeypatch, [many])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "QUESTIONSECRET"})
    assert response.status_code == 200
    assert response.json()["answer"] == "Not found in the readable sources."
    assert "QUESTIONSECRET" not in caplog.text and "INDEXER_LLM_API_KEY" not in caplog.text
    assert len(calls) == 4


@pytest.mark.anyio
async def test_tool_call_cap_applies_across_all_provider_turns(setup_web, monkeypatch, caplog):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    one = {"function": {"name": "search_context", "arguments": '{"queries":["retry"]}'}}
    four_calls = {"choices": [{"message": {"tool_calls": [one] * 4}}]}
    one_call = {"choices": [{"message": {"tool_calls": [one]}}]}
    calls = fake_provider(monkeypatch, [four_calls, four_calls, four_calls, one_call])
    with caplog.at_level(logging.INFO):
        response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "q"})
    assert response.status_code == 200
    assert len(calls) == 4
    assert caplog.text.count("search_context agent=") == 12


@pytest.mark.anyio
async def test_model_cannot_send_unbounded_query_lists(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    searcher = FakeSearcher(store)
    app = http_app(config, store, searcher, tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    huge = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "search_context",
                                "arguments": json.dumps({"queries": ["retry"] * 3000}),
                            }
                        }
                    ]
                }
            }
        ]
    }
    fake_provider(monkeypatch, [huge])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "q"})
    assert response.status_code == 200
    assert response.json()["answer"] == "Not found in the readable sources."
    assert not searcher.requests


@pytest.mark.anyio
async def test_personal_key_is_not_offered_or_accepted_when_admin_disallows_it(setup_web, monkeypatch):
    config, _, tokens, app = setup_web
    config.web_allow_personal_key = False
    page = await request(app, "GET", "/")
    assert 'id="personal-key-row" hidden' in page.text
    _, token = tokens.issue("asha", "browser")
    response = await request(app, "POST", "/api/login", body={"token": token, "personal_key": "sk-private"})
    assert response.status_code == 400


@pytest.mark.anyio
async def test_browser_forms_and_labels_support_non_developers(setup_web):
    _, _, _, app = setup_web
    page = await request(app, "GET", "/")
    script = await request(app, "GET", "/assets/app.js")
    assert 'id="login-form"' in page.text
    assert "login-form').onsubmit" in script.text
    assert "scrollIntoView" in script.text
    assert "Asking…" in script.text and "finally" in script.text
    assert "function title" in script.text and "r.ref}" not in script.text


@pytest.mark.anyio
async def test_personal_key_box_is_shown_only_when_admin_allows_it(setup_web):
    config, store, tokens, _ = setup_web
    config.web_allow_personal_key = True
    app = http_app(config, store, FakeSearcher(store), tokens)
    page = await request(app, "GET", "/")
    assert 'id="personal-key-row" hidden' not in page.text


@pytest.mark.anyio
async def test_ask_does_not_call_provider_for_person_with_no_readable_items(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    empty_person = "p-empty"
    _, token = tokens.issue(empty_person, "no-access")
    app = http_app(config, store, FakeSearcher(store), tokens)
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    calls = fake_provider(monkeypatch, [{"choices": [{"message": {"content": "No evidence."}}]}])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "anything?"})
    assert response.status_code == 400
    assert not calls


@pytest.mark.anyio
async def test_ask_failure_is_logged_as_failure_without_question_or_key(setup_web, monkeypatch, caplog):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token})
    cookie = login.cookies.get("indexer_session")

    class ErrorResponse:
        is_success = False

        @staticmethod
        def json():
            raise AssertionError("provider error payload should not be read")

    calls = fake_provider(monkeypatch, [{"ignored": True}])
    import indexer.web_ask as provider_module

    original = provider_module.httpx.AsyncClient

    class ErrorClient(original):
        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return ErrorResponse()

    monkeypatch.setattr(
        provider_module, "httpx", SimpleNamespace(AsyncClient=ErrorClient, Timeout=httpx.Timeout)
    )
    with caplog.at_level(logging.INFO):
        response = await request(
            app, "POST", "/api/ask", cookie=cookie, body={"question": "QUESTION-NEVER-LOG"}
        )
    assert response.status_code == 400
    assert "outcome=refused" in caplog.text
    assert "QUESTION-NEVER-LOG" not in caplog.text and "fake-company-secret" not in caplog.text


@pytest.mark.anyio
async def test_model_read_with_padded_ref_keeps_the_answer(setup_web, monkeypatch):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token})
    cookie = login.cookies.get("indexer_session")
    first = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_source",
                                "arguments": '{"ref":" slack:msg:1 ","thread":true}',
                            }
                        }
                    ]
                }
            }
        ]
    }
    second = {"choices": [{"message": {"content": "Found it."}}]}
    calls = fake_provider(monkeypatch, [first, second])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "why"})
    assert response.status_code == 200
    assert response.json()["answer"] == "Found it."
    assert any("retry storm" in json.dumps(call[1]["json"]) for call in calls[1:])


@pytest.mark.anyio
async def test_browser_read_and_search_do_not_block_event_loop(setup_web):
    _, store, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token})
    cookie = login.cookies.get("indexer_session")
    real = store.resolve_scope

    def slow(caller):
        time.sleep(0.2)
        return real(caller)

    store.resolve_scope = slow
    pending = asyncio.create_task(
        request(app, "POST", "/api/search", cookie=cookie, body={"queries": ["retry"]})
    )
    await asyncio.sleep(0.02)
    started = time.monotonic()
    ping = await request(app, "GET", "/api/session", cookie=cookie)
    elapsed = time.monotonic() - started
    await pending
    assert ping.status_code == 200
    assert elapsed < 0.1


@pytest.mark.anyio
async def test_cleartext_non_loopback_provider_url_is_rejected(tmp_path):
    config = Config(
        tmp_path,
        server_id="http-provider",
        web_llm_provider="anthropic",
        web_llm_base_url="http://llm.example/v1/messages",
        web_llm_model="fake",
    )
    with pytest.raises(Exception, match="https"):
        config._validate()


@pytest.mark.anyio
async def test_provider_slow_response_obeys_one_question_deadline(setup_web, monkeypatch):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")

    async def slow_response():
        await asyncio.sleep(0.05)
        return {"choices": [{"message": {"content": "Too late"}}]}

    fake_provider(monkeypatch, [slow_response])
    import indexer.web_ask as provider_module

    monkeypatch.setattr(provider_module, "ASK_TOTAL_SECONDS", 0.01)
    started = time.monotonic()
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "when"})
    assert time.monotonic() - started < 0.1
    assert response.status_code in (400, 502)
    assert "too long" in response.text.lower() or "server could not" in response.text.lower()


@pytest.mark.anyio
async def test_citations_only_include_complete_evidence_sent_to_provider(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    synthetic = [
        {
            "ref": f"slack:msg:{i}",
            "title": f"Title {i}",
            "source": "slack",
            "kind": "message",
            "created": "2026-12-28",
            "text": f"ref-evidence-{i} " + "x" * 4900,
        }
        for i in range(20)
    ]

    def search(self, *args, **kwargs):
        return {"results": synthetic, "result_id": "fake", "matches": {"ranked": len(synthetic)}}

    monkeypatch.setattr(ContextTools, "search_context", search)
    monkeypatch.setattr(
        ContextTools,
        "read_source",
        lambda self, session, ref, **kwargs: {"ref": ref, "parts": [{"ref": ref}]},
    )
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    search_call = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {"function": {"name": "search_context", "arguments": '{"queries":["ref-evidence"]}'}}
                    ]
                }
            }
        ]
    }
    final = {"choices": [{"message": {"content": "Evidence supports this."}}]}
    calls = fake_provider(monkeypatch, [search_call, final])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "facts?"})
    assert response.status_code == 200
    evidence = json.dumps(calls[-1][1]["json"])
    cited = [citation["ref"] for citation in response.json()["citations"]]
    assert cited and all(ref in evidence for ref in cited)


@pytest.mark.anyio
async def test_revoked_session_drops_token_and_personal_key(setup_web, monkeypatch):
    import indexer.web as web_module

    config, store, tokens, _ = setup_web
    instances = []

    class CapturedSessions(web_module.WebSessions):
        def __init__(self):
            super().__init__()
            instances.append(self)

    monkeypatch.setattr(web_module, "WebSessions", CapturedSessions)
    app = http_app(config, store, FakeSearcher(store), tokens)
    agent, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token, "personal_key": "personal-secret"})
    cookie = login.cookies.get("indexer_session")
    tokens.revoke(agent.id)
    session = await request(app, "GET", "/api/session", cookie=cookie)
    assert session.status_code == 401
    assert not instances[0]._tokens


@pytest.mark.anyio
async def test_expired_session_drops_token_and_personal_key(tmp_path, monkeypatch):
    import indexer.web as web_module

    now = [datetime.now(UTC)]
    config = Config(tmp_path, server_id="expiry-hardening", web_enabled=True)
    store = FakeStore(
        {"slack:channel:payments": ["asha"]}, [item("slack:msg:1", "slack:channel:payments", "retry storm")]
    )
    tokens = AgentTokens(config.db_path, config.server_id, clock=lambda: now[0])
    instances = []

    class CapturedSessions(web_module.WebSessions):
        def __init__(self):
            super().__init__()
            instances.append(self)

    monkeypatch.setattr(web_module, "WebSessions", CapturedSessions)
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "browser", ttl=timedelta(days=1))
    login = await request(app, "POST", "/api/login", body={"token": token, "personal_key": "personal-secret"})
    cookie = login.cookies.get("indexer_session")
    now[0] += timedelta(days=2)
    session = await request(app, "GET", "/api/session", cookie=cookie)
    assert session.status_code == 401
    assert not instances[0]._tokens


@pytest.mark.anyio
async def test_browser_and_mcp_share_rate_limit(setup_web):
    config, store, tokens, _ = setup_web
    config.calls_per_minute = 1
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    browser = await request(app, "POST", "/api/search", cookie=cookie, body={"queries": ["retry"]})
    assert browser.status_code == 200
    headers = {
        "Host": "127.0.0.1:8765",
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            mcp = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "search_context", "arguments": {"queries": ["retry"]}},
                },
            )
    assert mcp.status_code == 200
    assert mcp.json()["result"]["isError"] is True


@pytest.mark.anyio
async def test_session_identity_is_returned_and_cross_tab_signout_clears_all_content(setup_web):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token})
    cookie = login.cookies.get("indexer_session")
    identity = await request(app, "GET", "/api/session", cookie=cookie)
    searched = await request(app, "POST", "/api/search", cookie=cookie, body={"queries": ["retry"]})
    script = (await request(app, "GET", "/assets/app.js")).text
    assert identity.json().get("session_id")
    assert searched.headers.get("x-indexer-session") == identity.json()["session_id"]
    assert "BroadcastChannel" in script and "addEventListener('storage'" in script
    assert "addEventListener('focus'" in script and "visibilitychange" in script
    assert "clearPage" in script and "$('source').replaceChildren()" in script
    assert "source').replaceChildren()" in script.split("ask-form")[1]


@pytest.mark.anyio
async def test_long_evidence_is_cut_to_fit_the_model_budget(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    searcher = FakeSearcher(store)
    large = {"ref": "slack:msg:large", "title": "Large report", "source": "slack", "kind": "document",
             "author": "Asha", "created": "2026-12-28", "text": "Useful evidence " + "x" * 76_000}

    def search(self, *args, **kwargs):
        return {"results": [large], "result_id": "large-result", "matches": {"ranked": 1}}

    monkeypatch.setattr(ContextTools, "search_context", search)
    monkeypatch.setattr(
        ContextTools,
        "read_source",
        lambda self, session, ref, **kwargs: {"ref": ref, "parts": [{"ref": ref}]},
    )
    app = http_app(config, store, searcher, tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    tool = {"choices": [{"message": {"tool_calls": [{"function": {
        "name": "search_context", "arguments": '{"queries":["useful"]}'}}]}}]}
    final = {"choices": [{"message": {"content": "The report has evidence."}}]}
    calls = fake_provider(monkeypatch, [tool, final])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "what?"})
    evidence = json.dumps(calls[-1][1]["json"])
    assert len(evidence) <= 60_000
    assert "Useful evidence" in evidence
    assert response.json()["answer"] == "The report has evidence."


@pytest.mark.anyio
async def test_personal_key_hidden_rule_overrides_label_styles(setup_web):
    _, _, _, app = setup_web
    css = (await request(app, "GET", "/assets/app.css")).text
    assert "[hidden]{display:none!important}" in css.replace(" ", "")


@pytest.mark.anyio
async def test_access_removed_during_ask_removes_answer_and_citations(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    search = {"choices": [{"message": {"tool_calls": [{"function": {
        "name": "search_context", "arguments": '{"queries":["retry"]}'}}]}}]}
    final = {"choices": [{"message": {"content": "Private answer: retry storm."}}]}

    def remove_access(call_number):
        if call_number == 2:
            store.readers["slack:channel:payments"].discard("asha")

    fake_provider(monkeypatch, [search, final], remove_access)
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "private?"})
    assert response.status_code == 200
    assert response.json()["answer"] == "Not found in the readable sources."
    assert response.json()["citations"] == []


@pytest.mark.anyio
async def test_fourth_round_search_cannot_add_unseen_citations(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    index = [0]

    def search(self, *args, **kwargs):
        index[0] += 1
        row = {"ref": f"slack:msg:{index[0]}", "title": f"Report {index[0]}", "source": "slack",
               "kind": "document", "author": "Asha", "created": "2026-12-28", "text": f"evidence-{index[0]}"}
        return {"results": [row], "matches": {"ranked": 1}}

    monkeypatch.setattr(ContextTools, "search_context", search)
    monkeypatch.setattr(
        ContextTools,
        "read_source",
        lambda self, session, ref, **kwargs: {"ref": ref, "parts": [{"ref": ref}]},
    )
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    repeated = {"choices": [{"message": {"tool_calls": [{"function": {
        "name": "search_context", "arguments": '{"queries":["evidence"]}'}}]}}]}
    calls = fake_provider(monkeypatch, [repeated] * 4)
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "q"})
    assert len(calls) == 4
    citations = [citation["ref"] for citation in response.json()["citations"]]
    assert citations == ["slack:msg:1", "slack:msg:2", "slack:msg:3"]


@pytest.mark.anyio
async def test_five_parallel_model_tools_run_only_the_per_turn_cap(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    searcher = FakeSearcher(store)
    app = http_app(config, store, searcher, tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    one = {"function": {"name": "search_context", "arguments": '{"queries":["retry"]}'}}
    five = {"choices": [{"message": {"tool_calls": [one] * 5}}]}
    final = {"choices": [{"message": {"content": "Found it."}}]}
    calls = fake_provider(monkeypatch, [five, final])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "q"})
    assert response.status_code == 200
    assert len(calls) == 2
    assert len(searcher.requests) == 4


@pytest.mark.anyio
async def test_logout_removes_the_session_and_signout_clears_results(setup_web):
    _, _, tokens, app = setup_web
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    logout = await request(app, "POST", "/api/logout", cookie=cookie, body={})
    assert logout.status_code == 200
    assert (await request(app, "GET", "/api/session", cookie=cookie)).status_code == 401
    script = (await request(app, "GET", "/assets/app.js")).text
    assert "$('sign-out').onclick=async()=>{signedOut()" in script
    assert "function signedOut(){if(sessionId){clearPage()" in script


@pytest.mark.anyio
async def test_cli_revocation_is_swept_from_session_memory(setup_web, monkeypatch):
    import indexer.web as web_module

    config, store, tokens, _ = setup_web
    instances = []

    class CapturedSessions(web_module.WebSessions):
        def __init__(self):
            super().__init__()
            instances.append(self)

    monkeypatch.setattr(web_module, "WebSessions", CapturedSessions)
    app = http_app(config, store, FakeSearcher(store), tokens)
    agent, token = tokens.issue("asha", "browser")
    login = await request(app, "POST", "/api/login", body={"token": token, "personal_key": "private-key"})
    cookie = login.cookies.get("indexer_session")
    external = AgentTokens(config.db_path, config.server_id)
    assert external.revoke(agent.id)
    assert (await request(app, "GET", "/api/session", cookie=cookie)).status_code == 401
    assert not instances[0]._tokens


@pytest.mark.anyio
async def test_citation_labels_use_human_metadata_without_raw_refs(setup_web):
    _, _, _, app = setup_web
    script = (await request(app, "GET", "/assets/app.js")).text
    assert "[${c.ref}]" not in script
    assert "${title(c)}" in script and "c.author" in script and "c.created" in script


@pytest.mark.anyio
async def test_focus_check_keeps_unsent_login_form_and_error(setup_web):
    _, _, _, app = setup_web
    script = (await request(app, "GET", "/assets/app.js")).text
    assert "function signedOut(){if(sessionId){clearPage()" in script


@pytest.mark.anyio
async def test_citation_access_recheck_does_not_consume_rate_limit(setup_web, monkeypatch):
    config, store, tokens, _ = setup_web
    config.calls_per_minute = 2
    app = http_app(config, store, FakeSearcher(store), tokens)
    _, token = tokens.issue("asha", "browser")
    cookie = (await request(app, "POST", "/api/login", body={"token": token})).cookies.get("indexer_session")
    search = {"choices": [{"message": {"tool_calls": [{"function": {
        "name": "search_context", "arguments": '{"queries":["retry"]}'}}]}}]}
    final = {"choices": [{"message": {"content": "The retry storm was caused by a timeout."}}]}
    fake_provider(monkeypatch, [search, final])
    response = await request(app, "POST", "/api/ask", cookie=cookie, body={"question": "why?"})
    assert response.status_code == 200
    assert response.json()["answer"] == "The retry storm was caused by a timeout."
    assert response.json()["citations"]


@pytest.mark.anyio
async def test_unauthenticated_requests_do_not_sweep_all_sessions_each_time(setup_web, monkeypatch):
    config, store, tokens, app = setup_web
    for index in range(20):
        _, token = tokens.issue("asha", f"worker-{index}")
        response = await request(app, "POST", "/api/login", body={"token": token})
        assert response.status_code == 200
    calls = []
    verify = tokens.verify

    def counted(token):
        calls.append(token)
        return verify(token)

    monkeypatch.setattr(tokens, "verify", counted)
    calls.clear()
    first = await request(app, "GET", "/")
    second = await request(app, "GET", "/assets/app.css")
    assert first.status_code == second.status_code == 200
    assert len(calls) <= 20


@pytest.mark.anyio
async def test_cross_tab_session_notification_uses_both_channels(setup_web):
    _, _, _, app = setup_web
    script = (await request(app, "GET", "/assets/app.js")).text
    assert "new BroadcastChannel('indexer-session')" in script
    assert "sessionChannel.postMessage(message)" in script
    assert "addEventListener('storage'" in script
    assert "indexer-session-change" in script
