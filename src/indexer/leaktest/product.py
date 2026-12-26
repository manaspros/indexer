"""Our own product as a target, wired by app.build as a real installation is.

--target indexer.leaktest.product:direct    store and search, in process
--target indexer.leaktest.product:over_mcp  the MCP server, with agent tokens and every tool switched on
--target indexer.leaktest.product:over_http the same over HTTP, on a port of this machine
"""
from __future__ import annotations

import socket
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..app import App, build
from ..auth import AgentTokens
from ..config import Config
from ..models import AdminRules, Grant
from ..ports import Searcher, Store
from ..server import token_session
from .adapters import CrashingIndex, McpTarget, McpTools, ProductTarget
from .world import Identity

NO_LIMIT = 10**9

TOOLS = McpTools(
    search=lambda text: ("search_context", {"queries": [text]}),
    exact=lambda text: ("search_context", {"exact": [text]}),
    fetch=lambda ref: ("read_source", {"ref": ref, "thread": True}),
    links=lambda ref: ("get_entity", {"entity": ref}),
    history=lambda ref: ("get_history", {"entity": ref}),
    # A result_id is the server's only state between calls, and belongs to one agent.
    next_page=lambda result_id: ("search_context", {"queries": ["the"], "within": result_id}),
    cursor=r'"result_id": "(r_[^"]+)"',
    status=lambda reply: {s: str(c.get("synced_at")) for s, c in (reply or {}).get("coverage", {}).items()},
    ignore=r'"result_id": "r_[^"]+"',
)


class _Installation:
    """Opens products in a temporary folder, one after another, and signs agents in to the current one."""

    def __init__(self) -> None:
        self.folder = tempfile.TemporaryDirectory(prefix="leaktest-", ignore_cleanup_errors=True)
        self.app: App | None = None
        self.server: Any = None

    def open(self, rules: AdminRules, clock: Callable[[], datetime],
             crash: CrashingIndex) -> tuple[Store, Searcher]:
        home = Path(self.folder.name) / uuid4().hex
        home.mkdir()
        config = Config(home, server_id="leaktest", extra_tools=True, calls_per_minute=NO_LIMIT,
                        excluded_sources=rules.excluded_sources,
                        excluded_containers=rules.excluded_containers)
        self.app = build(config)
        # build() rightly offers neither of these to an installation. The tests fail if the names change.
        self.app.store._clock = clock
        self.app.store._indexes.append(crash)
        self.tokens = AgentTokens(home / "agents.db", config.server_id)
        # One server for everybody, as in a real installation, so that shared state can leak if it does.
        self.current: tuple[str, frozenset[str] | None] = ("", None)
        self.server = self.app.server(
            lambda: token_session(self.tokens, lambda: self.current[0], self.current[1])())
        return self.app.store, self.app.searcher

    def sign_in(self, identity: Identity) -> tuple[str, frozenset[str] | None] | None:
        assert self.app is not None
        person = self.app.store.person_for_email(identity.email)
        if person is None:
            return None
        _, token = self.tokens.issue(person, identity.id, identity.grant or Grant(private=True))
        return token, identity.session_sources


def direct() -> ProductTarget:
    installation = _Installation()
    target = ProductTarget(installation.open, "indexer, store and search")
    target.installation = installation      # keeps the folder until the target goes
    return target


class _OverMcp(McpTarget):
    def __init__(self) -> None:
        self.installation = _Installation()
        self.signed_in: dict[Identity, tuple[str, frozenset[str] | None]] = {}
        super().__init__(self._server_for, TOOLS, ProductTarget(self.installation.open),
                         "indexer, MCP server")

    def _server_for(self, identity: Identity) -> Any:
        session = self.installation.sign_in(identity)
        if session is None:
            return None
        self.signed_in[identity] = session
        return self.installation.server

    def _connection(self, identity: Identity) -> Any:
        connection = super()._connection(identity)
        # Calls come one at a time, so the server can read who is calling from here.
        self.installation.current = self.signed_in.get(identity, ("", None))
        return connection


def over_mcp() -> McpTarget:
    return _OverMcp()


class _HttpInstallation(_Installation):
    """Also serves the product, as `indexer serve` does."""
    url = ""

    def __init__(self) -> None:
        super().__init__()
        self.running: tuple[Any, threading.Thread] | None = None

    def open(self, rules: AdminRules, clock: Callable[[], datetime],
             crash: CrashingIndex) -> tuple[Store, Searcher]:
        self.stop()
        opened = super().open(rules, clock, crash)
        self._serve()
        return opened

    def _serve(self) -> None:
        import uvicorn

        assert self.app is not None
        listener = socket.create_server(("127.0.0.1", 0))
        self.app.config.port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.app.config.port}/mcp"
        server = uvicorn.Server(uvicorn.Config(self.app.http(self.tokens), log_config=None, access_log=False))
        thread = threading.Thread(target=server.run, args=([listener],), daemon=True)
        thread.start()
        while not server.started:
            if not thread.is_alive():
                raise RuntimeError("the HTTP server did not start")
            time.sleep(0.01)
        self.running = server, thread

    def stop(self) -> None:
        if self.running is not None:
            server, thread = self.running
            server.should_exit = True
            thread.join(timeout=10)
            self.running = None


@asynccontextmanager
async def _signed_in(url: str, token: str) -> AsyncIterator[Any]:
    import httpx2  # what the mcp client is built on
    from mcp.client.streamable_http import streamable_http_client

    async with (httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False,
                                   timeout=60) as http,
                streamable_http_client(url, http_client=http) as streams):
        yield streams


class _OverHttp(McpTarget):
    def __init__(self) -> None:
        self.installation = _HttpInstallation()
        super().__init__(self._server_for, TOOLS, ProductTarget(self.installation.open),
                         "indexer, MCP server over HTTP")

    def _server_for(self, identity: Identity) -> Any:
        # Over HTTP only the token can narrow an agent's sources.
        grant, only = identity.grant or Grant(private=True), identity.session_sources
        if only is not None:
            grant = replace(grant, sources=only if grant.sources is None else only & grant.sources)
        session = self.installation.sign_in(replace(identity, grant=grant))
        return session and _signed_in(self.installation.url, session[0])

    def close(self) -> None:
        self._hang_up()
        self.installation.stop()
        super().close()


def over_http() -> McpTarget:
    return _OverHttp()
