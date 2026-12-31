"""Small, same-origin browser interface for the existing search tools."""
# The embedded HTML, CSS and JavaScript are compact static assets.
# ruff: noqa: E501
from __future__ import annotations

import html
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .auth import AgentTokens
from .config import Config
from .models import Caller, Grant
from .server import ContextRunner, Session, token_session
from .tools import ContextTools, ToolFailure, for_display
from .web_ask import SessionExpired as _SessionExpired
from .web_ask import ask as _ask
from .web_oidc import ATTEMPT_SECONDS, Oidc, Refused
from .web_oidc import PATH as CALLBACK_PATH

log = logging.getLogger("indexer.web")
SESSION_SECONDS = 12 * 60 * 60

_HTML = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Company context</title><link rel="stylesheet" href="/assets/app.css"><main>
<h1>Company context</h1><p>Search sources you can open. Source text is shown as plain text.</p>
<section id="login"><!--company--><form id="login-form"><label>Indexer token <input id="token" type="password" autocomplete="off"></label>
<label id="personal-key-row" hidden>Personal API key (optional) <input id="personal-key" type="password" autocomplete="off"></label>
<button id="sign-in">Sign in</button><p id="login-message" role="status"></p></form></section>
<section id="search" hidden><button id="sign-out">Sign out</button><form id="search-form">
<label>Search <input id="query" required maxlength="500"></label><button>Search</button></form>
<form id="ask-form"><label>Ask <input id="question" maxlength="1000"></label><button>Ask</button></form>
<p id="message" role="status"></p><div id="results"></div><section id="source"></section></section>
</main><script src="/assets/app.js" defer></script></html>"""
_COMPANY = '<p><a href="/auth/start">Sign in with your company account</a></p>'
_FAILED = ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Company context</title>'
           '<link rel="stylesheet" href="/assets/app.css"><main><h1>Sign-in failed</h1>'
           '<p>Ask the person who runs this server if it keeps failing.</p><p><a href="/">Back</a></p></main></html>')
_WRONG_HOST = ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Company context</title>'
               '<link rel="stylesheet" href="/assets/app.css"><main><h1>Sign-in cannot start</h1>'
               '<p>This server is set up as PUBLIC, but requests reach it under another Host header. '
               'Open that address. If you did, the proxy in front must pass the Host header on '
               '(nginx: proxy_set_header Host $http_host;).</p></main></html>')
_JS = """const $=id=>document.getElementById(id);const headers={'Content-Type':'application/json'};let authEpoch=0;let sessionId=null;
const sessionChannel='BroadcastChannel' in window?new BroadcastChannel('indexer-session'):null;
function clearPage(){authEpoch++;$('results').replaceChildren();$('source').replaceChildren();$('message').textContent='';$('query').value='';$('question').value=''}
function signedOut(){if(sessionId){clearPage();$('login-message').textContent='';$('token').value='';$('personal-key').value=''}sessionId=null;$('login').hidden=false;$('search').hidden=true}
function switchSession(next){if(next===sessionId)return;clearPage();sessionId=next||null;if(sessionId){$('login').hidden=true;$('search').hidden=false}else signedOut()}
function announceSession(next){const message={id:next||null,at:Date.now()};if(sessionChannel)sessionChannel.postMessage(message);try{localStorage.setItem('indexer-session-change',JSON.stringify(message))}catch{}}
function remoteSession(message){const next=message&&message.id||null;if(next===sessionId)return;signedOut();if(next)check()}
if(sessionChannel)sessionChannel.onmessage=e=>remoteSession(e.data);window.addEventListener('storage',e=>{if(e.key==='indexer-session-change'&&e.newValue){try{remoteSession(JSON.parse(e.newValue))}catch{signedOut()}}});window.addEventListener('focus',()=>check());document.addEventListener('visibilitychange',()=>{if(!document.hidden)check()});
async function api(path,data){const epoch=authEpoch;const r=await fetch(path,{method:'POST',headers,body:JSON.stringify(data),cache:'no-store'});let b={};try{b=await r.json()}catch{}if(epoch!==authEpoch)throw Error('Session changed');const next=r.headers.get('X-Indexer-Session');if(path!=='/api/login'&&next&&sessionId&&next!==sessionId){switchSession(next);throw Error('Session changed')}if(r.status===401){signedOut();announceSession(null)}if(!r.ok)throw Error(b.error||'Request failed');return b}
function text(tag,value){const n=document.createElement(tag);n.textContent=value||'';return n}
function title(r){return r.title||r.thread_title||`${r.source||'Source'} ${r.kind||'item'}`}
async function check(){const epoch=authEpoch;try{const r=await fetch('/api/session',{cache:'no-store'});if(!r.ok)throw Error();const b=await r.json();if(epoch!==authEpoch)return;if(sessionId&&sessionId!==b.session_id)clearPage();sessionId=b.session_id;$('login').hidden=true;$('search').hidden=false}catch{if(epoch===authEpoch)signedOut()}}
document.addEventListener('DOMContentLoaded',()=>{check();$('login-form').onsubmit=async e=>{e.preventDefault();clearPage();try{const b=await api('/api/login',{token:$('token').value,personal_key:$('personal-key').value||null});sessionId=b.session_id;announceSession(sessionId);$('token').value='';$('personal-key').value='';$('login-message').textContent='Signed in';check()}catch(e){$('login-message').textContent=e.message}};
$('sign-out').onclick=async()=>{signedOut();announceSession(null);try{await api('/api/logout',{})}catch{}};
$('search-form').onsubmit=async e=>{e.preventDefault();$('results').replaceChildren();$('source').replaceChildren();$('message').textContent='Searching…';try{const b=await api('/api/search',{queries:[$('query').value]});$('message').textContent=b.message||`${b.results.length} results`;for(const r of b.results){const card=document.createElement('article');card.append(text('h2',title(r)),text('p',[r.author,r.created,r.source].filter(Boolean).join(' · ')),text('p',r.text));if(r.url){const a=text('a','Open source');a.href=r.url;a.rel='noreferrer';card.append(a)}const open=document.createElement('button');open.textContent='Open thread';open.onclick=async()=>{try{$('source').replaceChildren();let offset=1,d;do{d=await api('/api/read',{ref:r.ref,thread:true,offset,lines:400});for(const p of d.parts){const block=document.createElement('article');block.append(text('h3',title({source:d.source,...p})),text('p',[p.author,p.created].filter(Boolean).join(' · ')),text('pre',p.text));$('source').append(block)}offset=d.next_offset||0}while(offset);$('source').scrollIntoView({block:'start'})}catch(err){$('message').textContent=err.message}};card.append(open);$('results').append(card)}}catch(err){$('message').textContent=err.message}};
$('ask-form').onsubmit=async e=>{e.preventDefault();$('results').replaceChildren();$('source').replaceChildren();$('message').textContent='Asking…';try{const b=await api('/api/ask',{question:$('question').value});$('results').replaceChildren(text('p',b.answer));if(b.citations.length)$('results').append(text('h2',b.cited?'Sources cited in the answer':'Sources looked at, not necessarily used'));for(const c of b.citations){const p=document.createElement('p');p.append(text('span',`[${c.label}] ${title(c)} `));if(c.author||c.created)p.append(text('span',[c.author,c.created].filter(Boolean).join(' · ')));if(c.url){const a=text('a','Open source');a.href=c.url;a.rel='noreferrer';p.append(a)}$('results').append(p)}}catch(err){$('message').textContent=err.message}finally{if($('message').textContent==='Asking…')$('message').textContent=''}}});"""
_CSS = "body{font:16px system-ui,sans-serif;max-width:55rem;margin:2rem auto;padding:0 1rem;color:#17202a}label{display:block;margin:.8rem 0}[hidden]{display:none!important}input{font:inherit;max-width:100%;padding:.4rem}button{font:inherit;padding:.35rem .7rem}article{border-top:1px solid #bbb;padding:.5rem 0}pre{white-space:pre-wrap;overflow-wrap:anywhere}a{display:inline-block;margin:.5rem}"
MAX_BODY_BYTES = 64 * 1024


def _shown(value: object) -> object:
    """A reply as a person should read it. The page puts these fields on screen with textContent only."""
    if isinstance(value, list):
        return [_shown(child) for child in value]
    if not isinstance(value, dict):
        return value
    return {name: for_display(child) if name in ("title", "thread_title", "author", "text", "answer")
            and isinstance(child, str) else _shown(child) for name, child in value.items()}


class _BadBody(Exception):
    pass


class _LargeBody(Exception):
    pass


async def _json_body(request: Request) -> object:
    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > MAX_BODY_BYTES:
                raise _LargeBody
        except ValueError:
            raise _BadBody from None
    body = bytearray()
    try:
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY_BYTES:
                raise _LargeBody
        value = json.loads(body.decode("utf-8"))
    except _LargeBody:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise _BadBody from None

    def check(node: object, depth: int = 0) -> None:
        if depth > 20:
            raise _BadBody
        if isinstance(node, str):
            if any(0xD800 <= ord(char) <= 0xDFFF for char in node):
                raise _BadBody
        elif isinstance(node, list):
            for child in node:
                check(child, depth + 1)
        elif isinstance(node, dict):
            for key, child in node.items():
                check(key, depth + 1)
                check(child, depth + 1)

    check(value)
    return value


@dataclass(frozen=True)
class SignedIn:
    """Who company sign-in vouched for. Checked against the store again on every request."""
    email: str
    person_id: str


class WebSessions:
    def __init__(self) -> None:
        self._tokens: dict[str, tuple[str | SignedIn, str | None, str, float, str]] = {}
        self._lock = threading.Lock()
        self._last_sweep = 0.0

    def create(self, token: str | SignedIn, personal_key: str | None, agent_id: str, expires_at: float) -> tuple[str, str]:
        key = secrets.token_urlsafe(32)
        public_id = secrets.token_urlsafe(12)
        with self._lock:
            self._tokens[key] = (token, personal_key, agent_id, expires_at, public_id)
        return key, public_id

    def public_id(self, key: str | None) -> str | None:
        if not key:
            return None
        self.prune_expired()
        with self._lock:
            value = self._tokens.get(key)
            return value[4] if value else None

    def token(self, key: str | None) -> str | None:
        if not key:
            return None
        self.prune_expired()
        with self._lock:
            value = self._tokens.get(key)
            return value[0] if value and isinstance(value[0], str) else None

    def signed_in(self, key: str | None) -> SignedIn | None:
        if not key:
            return None
        self.prune_expired()
        with self._lock:
            value = self._tokens.get(key)
            return value[0] if value and isinstance(value[0], SignedIn) else None

    def personal_key(self, key: str | None) -> str | None:
        if not key:
            return None
        self.prune_expired()
        with self._lock:
            value = self._tokens.get(key)
            return value[1] if value and value[3] > time.time() else None

    def prune_expired(self) -> None:
        now = time.time()
        with self._lock:
            expired = [key for key, entry in self._tokens.items() if entry[3] <= now]
            for key in expired:
                self._tokens.pop(key, None)

    def sweep(self, tokens: AgentTokens) -> None:
        self.prune_expired()
        with self._lock:
            credentials = {entry[0] for entry in self._tokens.values() if isinstance(entry[0], str)}
        invalid = {token for token in credentials if tokens.verify(token) is None}
        for token in invalid:
            self.remove_token(token)

    def sweep_if_due(self, tokens: AgentTokens, interval: float = 5.0) -> None:
        now = time.monotonic()
        with self._lock:
            if now - self._last_sweep < interval:
                return
            self._last_sweep = now
        self.sweep(tokens)

    def remove(self, key: str | None) -> None:
        if key:
            with self._lock:
                self._tokens.pop(key, None)

    def remove_public(self, public_id: str | None) -> None:
        with self._lock:
            for key in [key for key, entry in self._tokens.items() if entry[4] == public_id]:
                del self._tokens[key]

    def remove_agent(self, agent_id: str) -> None:
        with self._lock:
            expired = [key for key, entry in self._tokens.items() if entry[2] == agent_id]
            for key in expired:
                self._tokens.pop(key, None)

    def remove_token(self, token: str) -> None:
        with self._lock:
            invalid = [key for key, entry in self._tokens.items() if entry[0] == token]
            for key in invalid:
                self._tokens.pop(key, None)


def add_web_routes(app, config: Config, tokens: AgentTokens, tools: ContextTools,
                   runner: ContextRunner, public: str) -> None:
    sessions = WebSessions()
    oidc = Oidc(config, public) if config.web_oidc_issuer else None
    wrong_host = _WRONG_HOST.replace("PUBLIC", html.escape(public))
    tokens.on_revoke(sessions.remove_agent)
    public_parts = urlsplit(public)
    secure = public_parts.scheme == "https"
    # The __Host- prefix makes a browser refuse such a cookie from a neighbouring subdomain or over http.
    prefix = "__Host-" if secure else ""
    session_cookie, attempt_cookie = f"{prefix}indexer_session", f"{prefix}indexer_oidc"
    # The public id of this browser's last session. Unlike the session cookie it comes along on the way back
    # from the provider, so that a new sign-in can end the old session. It opens nothing.
    last_cookie = f"{prefix}indexer_last"
    attempt_path = "/" if secure else CALLBACK_PATH     # __Host- cookies must have path "/"
    allowed_hosts = {public_parts.netloc.lower(), f"127.0.0.1:{config.port}",
                     f"localhost:{config.port}", f"[::1]:{config.port}"}
    origins = {public, f"http://127.0.0.1:{config.port}", f"http://localhost:{config.port}",
               f"http://[::1]:{config.port}"}

    def safe(request: Request, changing: bool = False) -> bool:
        sessions.sweep_if_due(tokens)
        host = request.headers.get("host", "").lower()
        origin = request.headers.get("origin")
        return host in allowed_hosts and (origin is None and not changing or origin in origins)

    def headers(response: Response, session_id: str | None = None) -> Response:
        response.headers["Content-Security-Policy"] = ("default-src 'none'; style-src 'self'; script-src 'self'; "
                                                        "connect-src 'self'; base-uri 'none'; form-action 'self'; "
                                                        "frame-ancestors 'none'; object-src 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store, private"
        if session_id:
            response.headers["X-Indexer-Session"] = session_id
        return response

    def session(request: Request) -> Session | None:
        key = request.cookies.get(session_cookie)
        if who := sessions.signed_in(key):
            if tools.store.person_to_sign_in(who.email) != who.person_id:
                sessions.remove(key)
                return None
            return Session(f"sso:{who.person_id}",
                           Caller(who.person_id, Grant(private=config.web_oidc_private)))
        raw = sessions.token(key)
        if raw and tokens.verify(raw) is None:
            sessions.remove_token(raw)
            raw = None
        return token_session(tokens, lambda: raw)()

    async def page(request: Request) -> Response:
        if not safe(request):
            return headers(Response(status_code=421))
        body = _HTML
        if oidc:
            body = body.replace("<!--company-->", _COMPANY)
        if not config.web_token_sign_in:
            body = body.replace('<form id="login-form">', '<form id="login-form" hidden>')
        if config.web_allow_personal_key:
            body = body.replace('id="personal-key-row" hidden', 'id="personal-key-row"')
        return headers(HTMLResponse(body))

    async def asset(request: Request) -> Response:
        if not safe(request):
            return headers(Response(status_code=421))
        content, kind = (_JS, "application/javascript") if request.path_params["name"] == "app.js" else (_CSS, "text/css")
        return headers(Response(content, media_type=kind))

    async def logged_in(request: Request) -> Response:
        if not safe(request):
            return headers(Response(status_code=421))
        who = session(request)
        session_id = sessions.public_id(request.cookies.get(session_cookie)) if who else None
        response = JSONResponse({"signed_in": True, "session_id": session_id}) if who else JSONResponse(
            {"error": "Sign in again."}, 401)
        return headers(response, session_id)

    async def login(request: Request) -> Response:
        if not safe(request, True):
            return headers(JSONResponse({"error": "Request refused."}, 403))
        if not config.web_token_sign_in:
            runner.audit.refused("sign_in")
            return headers(JSONResponse({"error": "Token sign-in is turned off."}, 403))
        try:
            data = await _json_body(request)
            token = data.get("token") if isinstance(data, dict) else None
            personal = data.get("personal_key") if isinstance(data, dict) else None
        except _LargeBody:
            return headers(JSONResponse({"error": "Request body is too large."}, 413))
        except _BadBody:
            return headers(JSONResponse({"error": "Invalid request body."}, 400))
        if not isinstance(data, dict):
            return headers(JSONResponse({"error": "Invalid request body."}, 400))
        agent = tokens.verify(token) if isinstance(token, str) and len(token) <= 200 else None
        if agent is None:
            await anyio.to_thread.run_sync(runner.audit.refused, "sign_in")
            return headers(JSONResponse({"error": "That token is not active."}, 401))
        if personal is not None and (not config.web_allow_personal_key or not isinstance(personal, str)
                                     or len(personal) > 500):
            return headers(JSONResponse({"error": "Personal API keys are not enabled."}, 400))
        key, session_id = sessions.create(token, personal, agent.id, agent.expires_at.timestamp())
        response = JSONResponse({"signed_in": True, "session_id": session_id})
        start_session(request, response, key, session_id)
        return headers(response, session_id)

    def start_session(request: Request, response: Response, key: str, session_id: str) -> None:
        """Give this browser the new session and end the one it had."""
        sessions.remove(request.cookies.get(session_cookie))
        sessions.remove_public(request.cookies.get(last_cookie))
        response.set_cookie(session_cookie, key, httponly=True, samesite="strict", secure=secure, path="/",
                            max_age=SESSION_SECONDS)
        response.set_cookie(last_cookie, session_id, httponly=True, samesite="lax", secure=secure, path="/",
                            max_age=SESSION_SECONDS)

    def refused_sign_in(why: str) -> Response:
        log.warning("company sign-in refused: %s", why)
        runner.audit.refused("sign_in")
        return HTMLResponse(_FAILED, 403)

    async def start_sign_in(request: Request) -> Response:
        if not safe(request):
            return headers(Response(status_code=421))
        # The provider sends the browser back to the public address, so the cookie has to be set there.
        if request.headers["host"].lower() != public_parts.netloc.lower():
            if "moved" not in request.query_params:
                return headers(RedirectResponse(public + "/auth/start?moved=1", 303))
            # Sent to the public address and still not arriving as it: something in between rewrites Host.
            log.warning("company sign-in needs the Host header of public_url; a proxy is rewriting it")
            return headers(HTMLResponse(wrong_host, 421))
        try:
            url, binding = await oidc.start()
        except Refused as why:
            return headers(refused_sign_in(str(why)))
        response = RedirectResponse(url, 303)
        # Lax, not Strict: the way back from the provider is a navigation from another site.
        response.set_cookie(attempt_cookie, binding, httponly=True, samesite="lax", secure=secure,
                            path=attempt_path, max_age=ATTEMPT_SECONDS)
        return headers(response)

    async def finish_sign_in(request: Request) -> Response:
        if not safe(request):
            return headers(Response(status_code=421))
        query = request.query_params
        used = True
        try:
            if len(query.multi_items()) != len(query):
                raise Refused("a parameter is repeated", keep_attempt=True)
            email = await oidc.finish(request.cookies.get(attempt_cookie), query)
            person = await anyio.to_thread.run_sync(tools.store.person_to_sign_in, email)
            if person is None:
                raise Refused("this email does not lead to one person seen lately in a source")
        except Refused as why:
            used = not why.keep_attempt
            response = refused_sign_in(str(why))
        except Exception as error:
            response = refused_sign_in(type(error).__name__)    # its message could quote the request
        else:
            key, session_id = sessions.create(SignedIn(email, person), None, f"sso:{person}",
                                              time.time() + SESSION_SECONDS)
            runner.audit.record("sign_in", None, person, None, None, "ok")
            response = RedirectResponse("/", 303)
            start_session(request, response, key, session_id)
        if used:
            response.delete_cookie(attempt_cookie, path=attempt_path, httponly=True, samesite="lax",
                                   secure=secure)
        return headers(response)

    async def logout(request: Request) -> Response:
        if not safe(request, True):
            return headers(JSONResponse({"error": "Request refused."}, 403))
        key = request.cookies.get(session_cookie)
        session_id = sessions.public_id(key)
        sessions.remove(key)
        response = JSONResponse({"signed_in": False})
        response.delete_cookie(session_cookie, path="/", httponly=True, samesite="strict", secure=secure)
        response.delete_cookie(last_cookie, path="/", httponly=True, samesite="lax", secure=secure)
        return headers(response, session_id)

    async def refused(request: Request, name: str) -> None:
        # With no session cookie nothing was refused but a stranger's post, which is not worth a record.
        if request.cookies.get(session_cookie):
            await anyio.to_thread.run_sync(runner.audit.refused, name)

    async def invoke(request: Request, name: str, work: Callable[[Session], object]) -> Response:
        if not safe(request, True):
            return headers(JSONResponse({"error": "Request refused."}, 403))
        who = session(request)
        if who is None:
            await refused(request, name)
            return headers(JSONResponse({"error": "Sign in again."}, 401))
        session_id = sessions.public_id(request.cookies.get(session_cookie))
        try:
            data = await _json_body(request)
            if not isinstance(data, dict):
                raise ToolFailure("Invalid request.")
            result = await anyio.to_thread.run_sync(
                lambda: runner.run(name, who, lambda current: work(current, data), data))
            return headers(JSONResponse(_shown(result)), session_id)
        except _LargeBody:
            return headers(JSONResponse({"error": "Request body is too large."}, 413), session_id)
        except _BadBody:
            return headers(JSONResponse({"error": "Invalid request body."}, 400), session_id)
        except ToolFailure as error:
            return headers(JSONResponse({"error": str(error)}, 400), session_id)
        except (ValueError, TypeError, KeyError):
            return headers(JSONResponse({"error": "Invalid request."}, 400), session_id)

    async def search(request: Request) -> Response:
        def run_search(who: Session, data: dict) -> object:
            queries = data.get("queries", [])
            if (not isinstance(queries, list) or not 1 <= len(queries) <= 3
                    or not all(isinstance(q, str) and 0 < len(q) <= 500 for q in queries)):
                raise ToolFailure("Give 1 to 3 search terms, each up to 500 characters.")
            return tools.search_context(who, queries, limit=20)
        return await invoke(request, "search_context", run_search)

    async def read(request: Request) -> Response:
        def run_read(who: Session, data: dict) -> object:
            ref, offset, lines = data.get("ref"), data.get("offset", 1), data.get("lines", 400)
            if not isinstance(ref, str) or not 0 < len(ref) <= 500:
                raise ToolFailure("Choose a source from the search results.")
            if type(offset) is not int or offset < 1 or type(lines) is not int or not 1 <= lines <= 400:
                raise ToolFailure("The requested page of source text is invalid.")
            return tools.read_source(who, ref, offset=offset, lines=lines, thread=data.get("thread") is True)
        return await invoke(request, "read_source", run_read)

    async def ask(request: Request) -> Response:
        async def answer(who: Session, data: dict) -> object:
            question = data.get("question")
            if not isinstance(question, str) or not question.strip() or len(question) > 1000:
                raise ToolFailure("Enter a question of up to 1,000 characters.")
            key = sessions.personal_key(request.cookies.get(session_cookie))
            if not config.web_send_company_text:
                raise ToolFailure("Ask is off until the administrator allows company text to be sent to the provider.")
            if key is None:
                key = os.environ.get(config.web_llm_key_env, "") or None
                if key and not config.web_send_company_text:
                    key = None
            if not config.web_llm_provider or not key:
                raise ToolFailure("Ask is not configured for this session. Search still works without an LLM key.")
            readable = await anyio.to_thread.run_sync(lambda: tools.store.resolve_scope(who.caller).containers)
            if not readable:
                raise ToolFailure("No readable sources are available for this account.")
            return await _ask(config, key, question.strip(), tools, runner,
                              reverify=lambda: session(request))
        if not safe(request, True):
            return headers(JSONResponse({"error": "Request refused."}, 403))
        who = session(request)
        if who is None:
            await refused(request, "ask")
            return headers(JSONResponse({"error": "Sign in again."}, 401))
        session_id = sessions.public_id(request.cookies.get(session_cookie))
        try:
            data = await _json_body(request)
            if not isinstance(data, dict):
                raise ToolFailure("Invalid request.")
            result = await runner.run_async("ask", who, lambda current: answer(current, data), data)
            return headers(JSONResponse(_shown(result)), session_id)
        except _SessionExpired:
            return headers(JSONResponse({"error": "Sign in again."}, 401), session_id)
        except _LargeBody:
            return headers(JSONResponse({"error": "Request body is too large."}, 413), session_id)
        except _BadBody:
            return headers(JSONResponse({"error": "Invalid request body."}, 400), session_id)
        except ToolFailure as error:
            return headers(JSONResponse({"error": str(error)}, 400), session_id)
        except Exception:
            return headers(JSONResponse({"error": "The server could not complete this call."}, 502), session_id)

    app.router.routes.extend([
        Route("/", page, methods=["GET"]),
        Route("/assets/{name:str}", asset, methods=["GET"]),
        Route("/api/session", logged_in, methods=["GET"]),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/search", search, methods=["POST"]),
        Route("/api/read", read, methods=["POST"]),
        Route("/api/ask", ask, methods=["POST"]),
    ])
    if oidc:
        app.router.routes.extend([
            Route("/auth/start", start_sign_in, methods=["GET"]),
            Route(CALLBACK_PATH, finish_sign_in, methods=["GET"]),
        ])
