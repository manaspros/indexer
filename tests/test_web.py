import httpx
import pytest
from server_fakes import FakeSearcher, FakeStore, item

from indexer.auth import AgentTokens
from indexer.config import Config
from indexer.server import http_app


@pytest.fixture
def web(tmp_path):
    config = Config(tmp_path, server_id="web-test")
    config.web_enabled = True
    store = FakeStore({"slack:channel:payments": ["asha", "ben"]},
                      [item("slack:msg:1", "slack:channel:payments", "retry storm")])
    tokens = AgentTokens(config.db_path, config.server_id)
    return http_app(config, store, FakeSearcher(store), tokens), tokens


async def request(web, method, path, **kwargs):
    transport = httpx.ASGITransport(app=web[0])
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        headers = {"Host": "127.0.0.1:8765"} | kwargs.pop("headers", {})
        if method == "POST":
            headers.setdefault("Origin", "http://127.0.0.1:8765")
        return await client.request(method, path, headers=headers, **kwargs)


@pytest.mark.anyio
async def test_web_off_by_default_and_routes_not_reachable(web, tmp_path):
    app, tokens = web
    config = Config(tmp_path, server_id="web-test")
    config.web_enabled = False
    store = FakeStore({"slack:channel:payments": ["asha"]},
                      [item("slack:msg:1", "slack:channel:payments", "retry storm")])
    app = http_app(config, store, FakeSearcher(store), tokens)
    response = await request((app, tokens), "GET", "/")
    assert response.status_code == 404


@pytest.mark.anyio
async def test_web_requires_cookie_and_rejects_cross_site_mutations(web):
    response = await request(web, "GET", "/")
    assert response.status_code == 200
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert "unsafe-inline" not in response.headers["content-security-policy"]
    assert "textContent" in (await request(web, "GET", "/assets/app.js")).text
    response = await request(web, "POST", "/api/login", json={"token": "idx_bad"},
                             headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    response = await request(web, "GET", "/", headers={"Host": "evil.example"})
    assert response.status_code == 421
    response = await request(web, "POST", "/api/search", json={"queries": ["retry"]})
    assert response.status_code == 401


@pytest.mark.anyio
async def test_web_cookie_keeps_token_scope_and_revocation_is_immediate(web):
    app, tokens = web
    agent, token = tokens.issue("asha", "web", grant=__import__("indexer.models", fromlist=["Grant"]).Grant(
        sources=frozenset({"github"})))
    login = await request(web, "POST", "/api/login", json={"token": token})
    assert login.status_code == 200
    cookie = login.cookies.get("indexer_session")
    assert cookie and "httponly" in login.headers["set-cookie"].lower()
    assert "samesite=strict" in login.headers["set-cookie"].lower()
    result = await request(web, "POST", "/api/search", json={"queries": ["retry"]},
                           cookies={"indexer_session": cookie})
    assert result.status_code == 200 and result.json()["results"] == []
    tokens.revoke(agent.id)
    result = await request(web, "POST", "/api/search", json={"queries": ["retry"]},
                           cookies={"indexer_session": cookie})
    assert result.status_code == 401


@pytest.mark.anyio
async def test_https_cookie_is_secure_and_llm_needs_admin_opt_in(web, tmp_path):
    from indexer.config import Config
    from indexer.server import http_app

    _, tokens = web
    config = Config(tmp_path, server_id="web-test", host="0.0.0.0", public_url="https://context.example",
                    web_enabled=True, web_llm_provider="openai-compatible",
                    web_llm_base_url="https://llm.example/v1/chat/completions", web_llm_model="model")
    store = FakeStore({"slack:channel:payments": ["asha"]},
                      [item("slack:msg:1", "slack:channel:payments", "retry storm")])
    app = http_app(config, store, FakeSearcher(store), tokens)
    secure_web = (app, tokens)
    login = await request(secure_web, "POST", "/api/login", json={"token": tokens.issue("asha", "a")[1]},
                          headers={"Host": "context.example", "Origin": "https://context.example"})
    assert "secure" in login.headers["set-cookie"].lower()
    cookie = login.cookies.get("indexer_session")
    ask = await request(secure_web, "POST", "/api/ask", json={"question": "what happened?"},
                        headers={"Host": "context.example", "Origin": "https://context.example",
                                 "Cookie": f"indexer_session={cookie}"})
    assert ask.status_code == 400
    assert "administrator allows" in ask.json()["error"]
