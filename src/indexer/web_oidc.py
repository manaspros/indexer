"""Company sign-in for the browser page: OpenID Connect's authorization code flow with PKCE.

This module answers one question, "which verified email did the provider vouch for, to this browser, just
now?". Who that is here, and what they may read, is decided by the store.

The ID token's signature is not checked. It is read only from the reply to our own request to the token
endpoint over TLS, which OpenID Connect Core 3.1.3.7 accepts in place of a signature. Never pass this module
a token that came any other way.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections.abc import Mapping
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx

from .config import Config, ConfigError, Secret, safe_web_address

PATH = "/auth/callback"
ATTEMPT_SECONDS = 10 * 60
# How many used attempts are remembered. Past this the oldest is forgotten, never a new sign-in refused.
MOST_USED = 10_000
_DISCOVERY_SECONDS = 60 * 60
_CLOCK_SKEW = 60
_TOKEN_AGE = 10 * 60
TRANSPORT: httpx.AsyncBaseTransport | None = None      # tests put a fake provider here


class Refused(Exception):
    """Why a sign-in was refused. The text is fixed, so it is safe to log: nothing of the request."""

    def __init__(self, why: str, keep_attempt: bool = False) -> None:
        super().__init__(why)
        self.keep_attempt = keep_attempt    # the reply was not this attempt's: leave it waiting


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Oidc:
    def __init__(self, config: Config, public: str) -> None:
        if not safe_web_address(public):
            raise ConfigError("Company sign-in needs public_url to be an https address")
        secret = os.environ.get(config.web_oidc_secret_env, "").strip()
        if not secret:
            raise ConfigError(f"Company sign-in is configured, but the environment variable "
                              f"{config.web_oidc_secret_env} has no client secret")
        self._secret = Secret(secret)
        self._issuer = config.web_oidc_issuer
        self._client_id = config.web_oidc_client_id
        self._domains = frozenset(domain.lower() for domain in config.web_oidc_domains)
        self._google = urlsplit(self._issuer).hostname == "accounts.google.com"
        self.redirect_uri = public + PATH
        # Attempts are not held here but in each browser's cookie, signed so that it cannot be changed.
        # So however many anyone starts, nobody else's attempt is pushed out.
        self._key = secrets.token_bytes(32)
        self._used: dict[str, float] = {}      # the state of each used attempt, and when it expires anyway
        self._lock = threading.Lock()
        self._found: tuple[float, dict] | None = None

    async def start(self) -> tuple[str, str]:
        """Where to send the browser, and the value its pre-sign-in cookie must hold on the way back."""
        endpoint = (await self._discovery())["authorization_endpoint"]
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        body = _b64(json.dumps([state, nonce, verifier, time.monotonic() + ATTEMPT_SECONDS]).encode())
        query = urlencode({
            "response_type": "code", "client_id": self._client_id, "redirect_uri": self.redirect_uri,
            "scope": "openid email", "state": state, "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest())})
        return endpoint + ("&" if "?" in endpoint else "?") + query, f"{body}.{self._sign(body)}"

    def _sign(self, body: str) -> str:
        return _b64(hmac.digest(self._key, body.encode("utf-8", "replace"), "sha256"))

    def _take(self, binding: str, state: str) -> tuple[str, str]:
        """The nonce and verifier of this browser's attempt, which `state` answers and which is now used."""
        body, _, mac = binding.partition(".")
        if not hmac.compare_digest(mac.encode("utf-8", "replace"), self._sign(body).encode()):
            raise Refused("no sign-in was in progress in this browser")
        padded = body + "=" * (-len(body) % 4)
        expected, nonce, verifier, expires = json.loads(base64.urlsafe_b64decode(padded))
        now = time.monotonic()
        if expires <= now:
            raise Refused("the sign-in took too long")
        # Checked before the attempt is used up: any web page can send a browser to the callback.
        if not secrets.compare_digest(state.encode("utf-8", "replace"), expected.encode()):
            raise Refused("wrong state", keep_attempt=True)
        with self._lock:
            for old in [old for old, until in self._used.items() if until <= now]:
                del self._used[old]
            if expected in self._used:
                raise Refused("this sign-in was already used")
            while len(self._used) >= MOST_USED:
                del self._used[next(iter(self._used))]
            self._used[expected] = expires
        return nonce, verifier

    async def finish(self, binding: str | None, query: Mapping[str, str]) -> str:
        """The verified email, or Refused."""
        nonce, verifier = self._take(binding or "", query.get("state", ""))
        if "error" in query:
            raise Refused("the provider returned an error")
        if query.get("iss", self._issuer) != self._issuer:
            raise Refused("the reply names another issuer")
        code = query.get("code")
        if not code:
            raise Refused("no code")
        found = await self._discovery()
        reply = await self._exchange(found, code, verifier)
        claims = self._claims(reply.get("id_token"), nonce)
        if "email" not in claims or "email_verified" not in claims:
            # Okta, for one, leaves these out of the ID token and answers them here.
            claims = claims | await self._userinfo(found, reply.get("access_token"), claims["sub"])
        return self._email(claims)

    def _client(self) -> httpx.AsyncClient:
        # Redirects are never followed: the secret and the code go only where the configuration points.
        return httpx.AsyncClient(transport=TRANSPORT, timeout=10, follow_redirects=False,
                                 trust_env=self._issuer.startswith("https:"))

    async def _json(self, method: str, url: str, **request) -> dict:
        try:
            async with self._client() as client:
                response = await client.request(method, url, **request)
            value = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError, RecursionError):
            value = None
        if not isinstance(value, dict):
            raise Refused(f"the provider did not answer as expected at {urlsplit(url).path}")
        return value

    async def _discovery(self) -> dict:
        if self._found and self._found[0] > time.monotonic():
            return self._found[1]
        found = await self._json("GET", self._issuer.rstrip("/") + "/.well-known/openid-configuration")
        if found.get("issuer") != self._issuer:
            raise Refused("discovery names another issuer")
        for name in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
            url = found.get(name)
            if url is None and name == "userinfo_endpoint":
                continue
            # An https issuer may not point us at plain http, even on this machine.
            if not isinstance(url, str) or not safe_web_address(url) or (
                    self._issuer.startswith("https:") and not url.startswith("https:")):
                raise Refused(f"discovery has an unsafe {name}")
        self._found = (time.monotonic() + _DISCOVERY_SECONDS, found)
        return found

    async def _exchange(self, found: dict, code: str, verifier: str) -> dict:
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                "code_verifier": verifier}
        methods = found.get("token_endpoint_auth_methods_supported")
        only = set(methods) if isinstance(methods, list) else set()
        if "client_secret_post" in only and "client_secret_basic" not in only:
            return await self._json("POST", found["token_endpoint"], data=form | {
                "client_id": self._client_id, "client_secret": self._secret.reveal()})
        return await self._json("POST", found["token_endpoint"], data=form,
                                auth=(quote_plus(self._client_id), quote_plus(self._secret.reveal())))

    def _claims(self, token: object, nonce: str) -> dict:
        try:
            _, payload, _ = str(token).split(".")
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (ValueError, RecursionError):
            claims = None
        if not isinstance(token, str) or not isinstance(claims, dict):
            raise Refused("no readable ID token")
        now = time.time()

        def number(name: str) -> float | None:
            value = claims.get(name)
            return value if type(value) in (int, float) else None

        if claims.get("iss") != self._issuer:
            raise Refused("wrong issuer")
        # No other audience is trusted, so none may be named.
        if claims.get("aud") not in (self._client_id, [self._client_id]):
            raise Refused("wrong audience")
        if claims.get("azp", self._client_id) != self._client_id:
            raise Refused("wrong authorized party")
        expires, issued = number("exp"), number("iat")
        if expires is None or expires <= now - _CLOCK_SKEW:
            raise Refused("the ID token has expired")
        if issued is None or not now - _TOKEN_AGE <= issued <= now + _CLOCK_SKEW:
            raise Refused("the ID token was not issued just now; check this machine's clock")
        if "nbf" in claims and (number("nbf") is None or claims["nbf"] > now + _CLOCK_SKEW):
            raise Refused("the ID token is not valid yet")
        sent = claims.get("nonce")
        if not isinstance(sent, str) or not secrets.compare_digest(sent.encode("utf-8", "replace"),
                                                                   nonce.encode()):
            raise Refused("wrong nonce")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise Refused("no subject")
        # Only a Google Workspace account has `hd`. Without it, anyone may have registered the address.
        hosted = claims.get("hd")
        if self._google and (not isinstance(hosted, str) or hosted.lower() not in self._domains):
            raise Refused("not an account of an allowed Google Workspace domain")
        return claims

    async def _userinfo(self, found: dict, access: object, subject: str) -> dict:
        url = found.get("userinfo_endpoint")
        if not url or not isinstance(access, str) or not access.isascii() or not access.isprintable():
            raise Refused("no email in the ID token and no way to ask for it")
        info = await self._json("GET", url, headers={"Authorization": f"Bearer {access}"})
        if info.get("sub") != subject:
            raise Refused("userinfo describes someone else")
        # Both from one place: a verified flag must belong to the address beside it.
        return {"email": info.get("email"), "email_verified": info.get("email_verified")}

    def _email(self, claims: dict) -> str:
        email = claims.get("email")
        if claims.get("email_verified") is not True:
            raise Refused("the email is not verified")
        # The store trims addresses when it compares them. A provider's is matched as it stands or not at all.
        if (not isinstance(email, str) or len(email) > 320 or email.count("@") != 1
                or any(char.isspace() or not char.isprintable() for char in email)):
            raise Refused("no usable email")
        domain = email.rpartition("@")[2]
        if self._domains and not (domain.isascii() and domain.lower() in self._domains):
            raise Refused("the email's domain is not allowed")
        return email
