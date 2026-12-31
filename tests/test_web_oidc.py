"""Company sign-in for the browser page, against a fake identity provider."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
from datetime import UTC, datetime
from urllib.parse import parse_qs, unquote_plus, urlsplit

import httpx
import pytest
from server_fakes import FakeSearcher

from indexer import audit, web_oidc
from indexer.auth import AgentTokens
from indexer.config import Config, ConfigError
from indexer.models import Acl, Container, Item, Principal, SyncBatch
from indexer.server import http_app
from indexer.store import SqliteStore as Store

SITE = "http://127.0.0.1:8765"
ISSUER = "https://idp.example"
CLIENT = "client-123"
SECRET = "client secret:/+"
PUBLIC = "slack:channel:payments"
PRIVATE = "slack:channel:private"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class FakeIdP:
    def __init__(self, issuer: str = ISSUER) -> None:
        self.issuer = issuer
        self.claims: dict = {}          # replaces claims of the next ID token; a None value removes one
        self.userinfo: dict | None = None
        self.discovery: dict = {}
        self.codes: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.issued: list[str] = []     # every token handed out

    def authorize(self, url: str, email: str = "asha@co.com") -> dict[str, str]:
        """The person approves at the provider: the query it sends back to the callback."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{self.issuer}/authorize"
        asked = {k: v[0] for k, v in parse_qs(parts.query).items()}
        assert asked["response_type"] == "code" and asked["client_id"] == CLIENT
        assert asked["code_challenge_method"] == "S256"
        assert {"openid", "email"} <= set(asked["scope"].split())
        code = secrets.token_urlsafe(16)
        self.codes[code] = asked | {"email": email}
        return {"code": code, "state": asked["state"]}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix(urlsplit(self.issuer).path.rstrip("/"))
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": self.issuer, "authorization_endpoint": f"{self.issuer}/authorize",
                "token_endpoint": f"{self.issuer}/token", "userinfo_endpoint": f"{self.issuer}/userinfo",
            } | self.discovery)
        if path == "/userinfo":
            if request.headers.get("authorization") != f"Bearer {self.issued[-1]}":
                return httpx.Response(401)
            return httpx.Response(200, json=self.userinfo or {})
        assert path == "/token" and request.method == "POST"
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        kind, _, value = request.headers["authorization"].partition(" ")
        client, _, secret = base64.b64decode(value).decode().partition(":")
        assert kind == "Basic" and (unquote_plus(client), unquote_plus(secret)) == (CLIENT, SECRET)
        asked = self.codes.pop(form.get("code", ""), None)
        if (asked is None or form["grant_type"] != "authorization_code"
                or form["redirect_uri"] != asked["redirect_uri"]
                or b64(hashlib.sha256(form["code_verifier"].encode()).digest()) != asked["code_challenge"]):
            return httpx.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": CLIENT, "sub": "subject-1", "iat": now, "exp": now + 300,
                  "nonce": asked["nonce"], "email": asked["email"], "email_verified": True} | self.claims
        claims = {k: v for k, v in claims.items() if v is not None}
        id_token = ".".join((b64(b'{"alg":"RS256"}'), b64(json.dumps(claims).encode()), b64(b"signature")))
        access = "access-" + secrets.token_urlsafe(16)
        self.issued += [id_token, access]
        return httpx.Response(200, json={"id_token": id_token, "access_token": access,
                                         "token_type": "Bearer"})


class World:
    def __init__(self, tmp_path, monkeypatch, idp: FakeIdP | None = None, **settings) -> None:
        self.idp = idp or FakeIdP()
        monkeypatch.setattr(web_oidc, "TRANSPORT", httpx.MockTransport(self.idp.handle))
        monkeypatch.setenv("TEST_OIDC_SECRET", SECRET)
        values = {"web_enabled": True, "web_oidc_issuer": self.idp.issuer, "web_oidc_client_id": CLIENT,
                  "web_oidc_secret_env": "TEST_OIDC_SECRET"} | settings
        self.config = Config(tmp_path, server_id="oidc-test", **values)
        self.store = Store(self.config.db_path)
        self.accounts = {"slack:user:asha": "asha@co.com", "slack:user:ben": "ben@co.com"}
        self.inactive: set[str] = set()
        self.members = {PRIVATE: ["slack:user:asha"]}
        self.sync()
        self.tokens = AgentTokens(self.config.db_path, self.config.server_id)
        self.app = http_app(self.config, self.store, FakeSearcher(_Chunks(self.store)), self.tokens)

    def sync(self) -> None:
        now = datetime.now(UTC)
        principals = [Principal(i, "slack", "user", i, email, True, active=i not in self.inactive)
                      for i, email in self.accounts.items()]
        containers = [
            Container(PUBLIC, "slack", "channel", "payments", Acl("members", frozenset(), now)),
            Container(PRIVATE, "slack", "channel", "private",
                      Acl("restricted", frozenset(self.members[PRIVATE]), now)),
        ]
        items = [Item("slack:msg:1", "slack", PUBLIC, "message", "one", "retry storm", now, now),
                 Item("slack:msg:2", "slack", PRIVATE, "message", "two", "secret invoice", now, now)]
        self.store.apply(SyncBatch("slack", now, containers=containers, principals=principals, items=items))

    def person(self, account: str = "slack:user:asha") -> str:
        return self.store.person_of(account)

    def browser(self, site: str = SITE) -> httpx.AsyncClient:
        """One browser. It applies no SameSite rules; those are asserted on the headers."""
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=site,
                                 headers={"Origin": site})


class _Chunks:
    """What FakeSearcher needs, from the real store."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def every_chunk(self):
        with self.store._snapshot() as db:
            rows = db.execute("SELECT id, item_id, container_id FROM chunks").fetchall()
        from indexer.models import Chunk
        text = {"slack:msg:1": "retry storm", "slack:msg:2": "secret invoice"}
        return [Chunk(i, item, container, 0, 0, "", text[item]) for i, item, container in rows]


async def get(browser, path, **params):
    # A navigation: no Origin header.
    request = browser.build_request("GET", path, params=params or None)
    del request.headers["origin"]
    return await browser.send(request)


async def begin(browser) -> str:
    response = await get(browser, "/auth/start")
    assert response.status_code == 303, response.text
    return response.headers["location"]


async def sign_in(world, browser, email="asha@co.com"):
    return await get(browser, "/auth/callback", **world.idp.authorize(await begin(browser), email))


async def search(browser, words="retry secret"):
    response = await browser.post("/api/search", json={"queries": [words]})
    return response.status_code, [row["ref"] for row in response.json().get("results", [])]


def refused(world, response, browser) -> None:
    assert response.status_code == 403, response.text
    assert "indexer_session" not in browser.cookies
    records = audit.read(world.config)
    assert records and records[-1]["tool"] == "sign_in" and records[-1]["outcome"] == "refused"


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.mark.anyio
async def test_off_unless_configured(tmp_path):
    config = Config(tmp_path, server_id="off", web_enabled=True)
    app = http_app(config, Store(config.db_path), None, AgentTokens(config.db_path, "off"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=SITE) as browser:
        assert (await browser.get("/auth/start")).status_code == 404
        assert (await browser.get("/auth/callback?code=a&state=b")).status_code == 404
        assert "/auth/start" not in (await browser.get("/")).text


@pytest.mark.anyio
async def test_sign_in_sees_own_access_only(world, caplog):
    caplog.set_level(logging.DEBUG)
    async with world.browser() as asha, world.browser() as ben:
        page = await get(asha, "/")
        assert "/auth/start" in page.text and 'id="token"' in page.text
        start = await get(asha, "/auth/start")
        pre = start.headers["set-cookie"].lower()
        assert "indexer_oidc=" in pre and "httponly" in pre and "samesite=lax" in pre
        assert "path=/auth/callback" in pre and "max-age=600" in pre
        back = world.idp.authorize(start.headers["location"])
        asked = {k: v[0] for k, v in parse_qs(urlsplit(start.headers["location"]).query).items()}
        assert asked["redirect_uri"] == SITE + "/auth/callback"
        done = await get(asha, "/auth/callback", **back)
        assert done.status_code == 303 and done.headers["location"] == "/"
        cookies = [c.lower() for c in done.headers.get_list("set-cookie")]
        session = next(c for c in cookies if c.startswith("indexer_session="))
        assert "samesite=strict" in session and "httponly" in session and "max-age=43200" in session
        assert (await asha.get("/api/session")).status_code == 200
        assert await search(asha) == (200, ["slack:msg:1"])     # private is off by default
        await sign_in(world, ben, "ben@co.com")
        assert await search(ben) == (200, ["slack:msg:1"])
    records = [r for r in audit.read(world.config) if r["tool"] == "sign_in"]
    assert [(r["person"], r["outcome"]) for r in records] == [
        (world.person(), "ok"), (world.person("slack:user:ben"), "ok")]
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("indexer"))
    logged += json.dumps(audit.read(world.config))
    for secret in (SECRET, back["code"], back["state"], *world.idp.issued):
        assert secret not in logged


@pytest.mark.anyio
async def test_private_only_when_the_admin_allows_it(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, web_oidc_private=True)
    async with world.browser() as asha, world.browser() as ben:
        await sign_in(world, asha)
        assert await search(asha) == (200, ["slack:msg:1", "slack:msg:2"])
        await sign_in(world, ben, "ben@co.com")
        assert await search(ben) == (200, ["slack:msg:1"])
        world.members[PRIVATE] = []
        world.sync()
        assert await search(asha) == (200, ["slack:msg:1"])


@pytest.mark.anyio
@pytest.mark.parametrize("claims", [
    {"nonce": "another"}, {"nonce": None}, {"aud": "another"}, {"aud": [CLIENT, "another"]}, {"aud": None},
    {"azp": "another"}, {"iss": "https://evil.example"}, {"iss": ISSUER + "/"}, {"exp": 1}, {"exp": None},
    {"exp": "9999999999"}, {"iat": None}, {"iat": 1}, {"iat": 9999999999}, {"nbf": 9999999999},
    {"sub": None}, {"email_verified": False}, {"email_verified": "true"}, {"email_verified": 1},
    {"email_verified": None}, {"email": None}, {"email": ["asha@co.com"]},
    {"email": "nobody@co.com"},
], ids=json.dumps)
async def test_bad_id_token_is_refused(world, claims):
    world.idp.claims = claims
    async with world.browser() as browser:
        refused(world, await sign_in(world, browser), browser)


@pytest.mark.anyio
async def test_ambiguous_email_is_refused(world):
    world.accounts["slack:user:other"] = "asha@co.com"      # two accounts of one source
    world.sync()
    async with world.browser() as browser:
        refused(world, await sign_in(world, browser), browser)


@pytest.mark.anyio
async def test_wrong_state_and_wrong_browser_are_refused(world):
    async with world.browser() as browser, world.browser() as victim:
        back = world.idp.authorize(await begin(browser))
        refused(world, await get(browser, "/auth/callback", code=back["code"], state="wrong"), browser)
        # another browser, with no cookie or with its own
        back = world.idp.authorize(await begin(browser))
        refused(world, await get(victim, "/auth/callback", **back), victim)
        await begin(victim)
        refused(world, await get(victim, "/auth/callback", **back), victim)
    assert not [r for r in world.idp.requests if r.url.path == "/token"]


@pytest.mark.anyio
async def test_replayed_code_and_callback_are_refused(world):
    async with world.browser() as browser, world.browser() as other:
        start = await begin(browser)
        binding = browser.cookies["indexer_oidc"]
        back = world.idp.authorize(start)
        assert (await get(browser, "/auth/callback", **back)).status_code == 303
        other.cookies.set("indexer_oidc", binding, path="/auth/callback")
        refused(world, await get(other, "/auth/callback", **back), other)    # same callback again
        fresh = world.idp.authorize(await begin(other))
        refused(world, await get(other, "/auth/callback", code=back["code"], state=fresh["state"]), other)


@pytest.mark.anyio
async def test_attempt_expires(world, monkeypatch):
    async with world.browser() as browser:
        back = world.idp.authorize(await begin(browser))
        later = time.monotonic() + 601
        monkeypatch.setattr(web_oidc.time, "monotonic", lambda: later)
        refused(world, await get(browser, "/auth/callback", **back), browser)


@pytest.mark.anyio
async def test_provider_error_and_other_issuer_parameter_are_refused(world):
    async with world.browser() as browser:
        state = world.idp.authorize(await begin(browser))["state"]
        refused(world, await get(browser, "/auth/callback", error="access_denied", state=state), browser)
        back = world.idp.authorize(await begin(browser))
        refused(world, await get(browser, "/auth/callback", iss="https://evil.example", **back), browser)


@pytest.mark.anyio
@pytest.mark.parametrize("discovery", [
    {"issuer": "https://evil.example"}, {"issuer": ISSUER + "/"},
    {"token_endpoint": "http://idp.example/token"}, {"token_endpoint": "http://127.0.0.1:1/token"},
    {"authorization_endpoint": "javascript:alert(1)"}, {"userinfo_endpoint": "http://idp.example/userinfo"},
])
async def test_unsafe_discovery_is_refused(world, discovery):
    world.idp.discovery = discovery
    async with world.browser() as browser:
        response = await get(browser, "/auth/start")
        assert response.status_code == 403 and "location" not in response.headers


@pytest.mark.anyio
async def test_redirects_from_the_provider_are_not_followed(world, monkeypatch):
    seen = []

    def redirect(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://evil.example/x"})

    monkeypatch.setattr(web_oidc, "TRANSPORT", httpx.MockTransport(redirect))
    async with world.browser() as browser:
        assert (await get(browser, "/auth/start")).status_code == 403
    assert seen == [ISSUER + "/.well-known/openid-configuration"]


@pytest.mark.anyio
async def test_email_from_userinfo_when_the_id_token_has_none(world):
    """Okta leaves the email out of the ID token in the code flow."""
    world.idp.claims = {"email": None, "email_verified": None}
    async with world.browser() as browser:
        world.idp.userinfo = {"sub": "someone-else", "email": "asha@co.com", "email_verified": True}
        refused(world, await sign_in(world, browser), browser)
        world.idp.userinfo = {"sub": "subject-1", "email": "asha@co.com", "email_verified": "true"}
        refused(world, await sign_in(world, browser), browser)
        world.idp.userinfo = {"sub": "subject-1", "email": "asha@co.com", "email_verified": True}
        assert (await sign_in(world, browser)).status_code == 303


@pytest.mark.anyio
async def test_allowed_domains(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, web_oidc_domains=frozenset({"Other.com"}))
    async with world.browser() as browser:
        refused(world, await sign_in(world, browser), browser)


@pytest.mark.anyio
@pytest.mark.parametrize(("hd", "status"), [(None, 403), ("evil.com", 403), (["co.com"], 403),
                                            ("co.com", 303)])
async def test_google_needs_the_hosted_domain(tmp_path, monkeypatch, hd, status):
    world = World(tmp_path, monkeypatch, FakeIdP("https://accounts.google.com"),
                  web_oidc_domains=frozenset({"co.com"}))
    world.idp.claims = {"hd": hd}
    async with world.browser() as browser:
        assert (await sign_in(world, browser)).status_code == status


@pytest.mark.anyio
@pytest.mark.parametrize("revoke", ["deactivated", "unlinked", "shared", "gone"])
async def test_access_revoked_while_signed_in(world, revoke):
    async with world.browser() as browser:
        if revoke == "unlinked":
            # Asha signs in with a second address, on an account the administrator then takes away.
            world.accounts["slack:user:asha"] = "asha@co.com"
            world.store.apply(SyncBatch("github", datetime.now(UTC), principals=[
                Principal("github:user:a", "github", "user", "a", "asha@personal.com", True)]))
            world.store.link_person(world.person(), "github:user:a")
            await sign_in(world, browser, "asha@personal.com")
        else:
            await sign_in(world, browser)
        assert await search(browser) == (200, ["slack:msg:1"])
        if revoke == "deactivated":
            world.inactive.add("slack:user:asha")
        elif revoke == "shared":
            world.accounts["slack:user:new"] = "asha@co.com"
        elif revoke == "gone":
            world.accounts["slack:user:asha"] = "renamed@co.com"
        if revoke == "unlinked":
            world.store.unlink_person(world.person(), "github:user:a")
        else:
            world.sync()
        assert (await search(browser))[0] == 401
        assert (await browser.get("/api/session")).status_code == 401
        assert (await browser.post("/api/read", json={"ref": "slack:msg:1"})).status_code == 401
        assert (await browser.post("/api/ask", json={"question": "q"})).status_code == 401


@pytest.mark.anyio
async def test_sign_out_and_expiry(world, monkeypatch):
    async with world.browser() as browser:
        await sign_in(world, browser)
        key = browser.cookies["indexer_session"]
        assert (await browser.post("/api/logout", json={}, headers={"Origin": "https://evil.example"})
                ).status_code == 403
        assert (await browser.post("/api/logout", json={})).status_code == 200
        browser.cookies.set("indexer_session", key)
        assert (await search(browser))[0] == 401
        browser.cookies.clear()
        await sign_in(world, browser)
        later = time.time() + 12 * 60 * 60 + 1
        monkeypatch.setattr(time, "time", lambda: later)
        assert (await search(browser))[0] == 401


@pytest.mark.anyio
async def test_token_sign_in_stays_unless_turned_off(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, web_token_sign_in=False)
    _, token = world.tokens.issue(world.person(), "browser")
    async with world.browser() as browser:
        assert 'id="login-form" hidden' in (await get(browser, "/")).text
        assert (await browser.post("/api/login", json={"token": token})).status_code == 403
        assert "indexer_session" not in browser.cookies
    other = World(tmp_path, monkeypatch)
    async with other.browser() as browser:
        assert (await browser.post("/api/login", json={"token": token})).status_code == 200


@pytest.mark.anyio
async def test_start_moves_to_the_registered_address_first(world):
    """The pre-login cookie must be set on the host the provider sends the browser back to."""
    async with world.browser() as browser:
        response = await browser.get("/auth/start", headers={"Host": "localhost:8765", "Origin": SITE})
        assert response.status_code == 303
        assert response.headers["location"] == SITE + "/auth/start?moved=1"
        assert "set-cookie" not in response.headers


@pytest.mark.parametrize("settings", [
    {"web_oidc_issuer": ISSUER},
    {"web_oidc_client_id": CLIENT},
    {"web_token_sign_in": False},
    {"web_oidc_issuer": "http://idp.example", "web_oidc_client_id": "c", "web_oidc_secret_env": "S"},
    {"web_oidc_issuer": ISSUER + "?x=1", "web_oidc_client_id": "c", "web_oidc_secret_env": "S"},
    {"web_oidc_issuer": ISSUER, "web_oidc_client_id": "c", "web_oidc_secret_env": "not a name"},
    {"web_oidc_issuer": "https://accounts.google.com", "web_oidc_client_id": "c",
     "web_oidc_secret_env": "S"},
    {"web_oidc_issuer": ISSUER, "web_oidc_client_id": "c", "web_oidc_secret_env": "S",
     "web_oidc_domains": frozenset({"@co.com"})},
])
def test_incomplete_or_unsafe_settings_are_rejected(tmp_path, settings):
    with pytest.raises(ConfigError):
        Config(tmp_path, server_id="x", **settings).save()


def test_missing_secret_or_plain_public_address_stops_the_server(tmp_path, monkeypatch):
    values = {"web_enabled": True, "web_oidc_issuer": ISSUER, "web_oidc_client_id": CLIENT,
              "web_oidc_secret_env": "TEST_OIDC_SECRET"}
    config = Config(tmp_path, server_id="x", **values)
    store, tokens = Store(config.db_path), AgentTokens(config.db_path, "x")
    monkeypatch.delenv("TEST_OIDC_SECRET", raising=False)
    with pytest.raises(ConfigError):
        http_app(config, store, None, tokens)
    monkeypatch.setenv("TEST_OIDC_SECRET", SECRET)
    config.public_url = "http://context.example"
    with pytest.raises(ConfigError):
        http_app(config, store, None, tokens)


def test_settings_survive_saving(tmp_path):
    config = Config(tmp_path, server_id="x", web_oidc_issuer=ISSUER, web_oidc_client_id=CLIENT,
                    web_oidc_secret_env="S", web_oidc_domains=frozenset({"co.com"}))
    config.save()
    assert Config.load(tmp_path) == config


@pytest.mark.anyio
async def test_an_address_that_may_have_changed_hands_is_refused(world):
    """One account is deactivated, another still has the address: it may be a new hire's by now."""
    world.store.apply(SyncBatch("github", datetime.now(UTC), principals=[
        Principal("github:user:a", "github", "user", "a", "asha@co.com", True)]))
    async with world.browser() as browser, world.browser() as later:
        await sign_in(world, browser)
        assert await search(browser) == (200, ["slack:msg:1"])
        world.inactive.add("slack:user:asha")
        world.sync()
        assert world.store.person_for_email("asha@co.com") is not None
        assert (await search(browser))[0] == 401
        refused(world, await sign_in(world, later), later)


HTTPS = "https://context.example"


def set_cookies(response, name):
    return [c.lower() for c in response.headers.get_list("set-cookie") if c.startswith(name + "=")]


def age(world, source="slack", days=30):
    """As if the source was last read that long ago."""
    with world.store._transaction() as db:
        db.execute("UPDATE principals SET observed_at = observed_at - ? WHERE source = ?",
                   (days * 86400, source))


@pytest.mark.anyio
async def test_a_stale_account_record_signs_nobody_in(world):
    """Another fresh account of the person does not vouch for an address it does not have."""
    world.store.apply(SyncBatch("github", datetime.now(UTC), principals=[
        Principal("github:user:a", "github", "user", "a", "asha@personal.com", True)]))
    world.store.link_person(world.person(), "github:user:a")
    async with world.browser() as browser, world.browser() as later:
        await sign_in(world, browser)
        assert (await search(browser))[0] == 200
        age(world)
        assert (await search(browser))[0] == 401
        refused(world, await sign_in(world, later), later)


@pytest.mark.anyio
async def test_a_hand_added_record_alone_signs_nobody_in(world):
    person = world.store.add_person("Carol", "carol@co.com")
    async with world.browser() as browser:
        refused(world, await sign_in(world, browser, "carol@co.com"), browser)
        # nor when a source account under another address is linked to it
        world.store.link_person(person, "slack:user:ben")
        refused(world, await sign_in(world, browser, "carol@co.com"), browser)


@pytest.mark.anyio
@pytest.mark.parametrize("email", [" asha@co.com", "asha@co.com ", "asha@co.com\n", "\u3000asha@co.com",
                                   "\x1fasha@co.com", "\xa0asha@co.com", "as ha@co.com",
                                   "asha\u200b@co.com"], ids=ascii)
async def test_email_with_space_or_control_characters_is_refused(world, email):
    async with world.browser() as browser:
        refused(world, await sign_in(world, browser, email), browser)


@pytest.mark.anyio
async def test_a_proxy_that_rewrites_host_gets_an_explanation_not_a_loop(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, public_url=HTTPS)
    async with world.browser() as browser:          # every request arrives as Host: 127.0.0.1:8765
        first = await get(browser, "/auth/start")
        assert first.status_code == 303
        second = await get(browser, first.headers["location"].removeprefix(HTTPS).split("?")[0], moved="1")
        assert second.status_code == 421 and "location" not in second.headers
        assert "Host" in second.text and HTTPS in second.text


@pytest.mark.anyio
async def test_a_flood_of_starts_does_not_stop_anyone_signing_in(world, monkeypatch):
    monkeypatch.setattr(web_oidc, "MOST_USED", 5)
    async with world.browser() as browser, world.browser() as attacker:
        back = world.idp.authorize(await begin(browser))
        for _ in range(50):
            attacker.cookies.clear()
            await begin(attacker)
        assert (await get(browser, "/auth/callback", **back)).status_code == 303


@pytest.mark.anyio
async def test_the_attempt_cookie_cannot_be_altered(world):
    async with world.browser() as browser:
        back = world.idp.authorize(await begin(browser))
        body, _, mac = browser.cookies["indexer_oidc"].partition(".")
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        data[-1] += 3600
        browser.cookies.clear()
        browser.cookies.set("indexer_oidc", b64(json.dumps(data).encode()) + "." + mac, path="/auth/callback")
        refused(world, await get(browser, "/auth/callback", **back), browser)


@pytest.mark.anyio
@pytest.mark.parametrize("first_try", ["succeeds", "fails"])
async def test_an_attempt_works_once(world, first_try):
    async with world.browser() as browser:
        url = await begin(browser)
        binding = browser.cookies["indexer_oidc"]
        one, two = world.idp.authorize(url), world.idp.authorize(url)   # two good codes for one attempt
        if first_try == "fails":
            one["code"] = "junk"
        done = await get(browser, "/auth/callback", **one)
        assert done.status_code == (303 if first_try == "succeeds" else 403)
        gone = set_cookies(done, "indexer_oidc")
        assert gone and "max-age=0" in gone[0]
        browser.cookies.clear()
        browser.cookies.set("indexer_oidc", binding, path="/auth/callback")
        refused(world, await get(browser, "/auth/callback", **two), browser)


@pytest.mark.anyio
async def test_a_wrong_state_does_not_use_up_the_attempt(world):
    """Any web page can send a browser to the callback."""
    async with world.browser() as browser:
        back = world.idp.authorize(await begin(browser))
        foreign = await get(browser, "/auth/callback", code="junk", state="junk")
        assert foreign.status_code == 403 and not set_cookies(foreign, "indexer_oidc")
        assert (await get(browser, "/auth/callback", **back)).status_code == 303


@pytest.mark.anyio
async def test_used_attempts_are_capped(world, monkeypatch):
    monkeypatch.setattr(web_oidc, "MOST_USED", 2)
    oidc = web_oidc.Oidc(world.config, SITE)
    for _ in range(4):
        url, binding = await oidc.start()
        assert await oidc.finish(binding, world.idp.authorize(url)) == "asha@co.com"
    assert len(oidc._used) == 2


@pytest.mark.anyio
async def test_a_repeated_parameter_is_refused(world):
    async with world.browser() as browser:
        back = world.idp.authorize(await begin(browser))
        refused(world, await get(browser, "/auth/callback", code=back["code"],
                                 state=[back["state"], back["state"]]), browser)


@pytest.mark.anyio
async def test_a_domain_that_only_lowercases_to_an_allowed_one_is_refused(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, web_oidc_domains=frozenset({"ok.com"}))
    email = "asha@o\u212a.com"          # the Kelvin sign, which lowercases to k
    world.accounts["slack:user:asha"] = email
    world.sync()
    assert world.store.person_for_email(email)
    async with world.browser() as browser:
        refused(world, await sign_in(world, browser, email), browser)


@pytest.mark.anyio
async def test_an_unexpected_error_logs_only_its_type(world, monkeypatch, caplog):
    def broken(email):
        raise RuntimeError("code=quoted-secret")

    monkeypatch.setattr(world.store, "person_to_sign_in", broken)
    async with world.browser() as browser:
        refused(world, await sign_in(world, browser), browser)
    assert "RuntimeError" in caplog.text and "quoted-secret" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["company", "token"])
async def test_a_new_sign_in_ends_the_previous_session(world, how):
    _, token = world.tokens.issue(world.person(), "browser")
    async with world.browser() as browser, world.browser() as thief:
        await sign_in(world, browser)
        old = browser.cookies["indexer_session"]
        if how == "company":
            back = world.idp.authorize(await begin(browser), "ben@co.com")
            browser.cookies.delete("indexer_session")   # Strict: not sent on the way back from the provider
            assert (await get(browser, "/auth/callback", **back)).status_code == 303
        else:
            assert (await browser.post("/api/login", json={"token": token})).status_code == 200
        thief.cookies.set("indexer_session", old)
        assert (await thief.get("/api/session")).status_code == 401
        assert (await browser.get("/api/session")).status_code == 200


@pytest.mark.anyio
async def test_https_cookies_are_host_bound(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, public_url=HTTPS)
    async with world.browser(HTTPS) as browser:
        host = {"Host": "context.example"}
        browser.headers.update(host)
        start = await get(browser, "/auth/start")
        done = await get(browser, "/auth/callback", **world.idp.authorize(start.headers["location"]))
        assert done.status_code == 303
        for response, name in ((start, "__Host-indexer_oidc"), (done, "__Host-indexer_session"),
                               (done, "__Host-indexer_last"), (done, "__Host-indexer_oidc")):
            [cookie] = set_cookies(response, name)
            assert "; secure" in cookie and "; path=/;" in cookie + ";" and "domain=" not in cookie
        assert (await browser.get("/api/session")).status_code == 200
        out = await browser.post("/api/logout", json={})
        assert set_cookies(out, "__Host-indexer_session") and set_cookies(out, "__Host-indexer_last")
        assert (await browser.get("/api/session")).status_code == 401
