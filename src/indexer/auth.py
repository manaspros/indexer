"""Agent tokens. One token means one agent, acting for one person, under one grant."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import weakref
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .models import Caller, Grant

PREFIX = "idx_"
DEFAULT_TTL = timedelta(days=90)
MAX_TTL = timedelta(days=365)

SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_agents (
    id TEXT PRIMARY KEY,
    person_id TEXT NOT NULL,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    grant_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revoked_at REAL
)
"""


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Agent:
    id: str
    person_id: str
    name: str
    grant: Grant
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None

    def state(self, now: datetime) -> str:
        if self.revoked_at is not None:
            return "revoked"
        return "active" if now < self.expires_at else "expired"

    def caller(self) -> Caller:
        return Caller(self.person_id, self.grant)


def _dump_grant(grant: Grant) -> str:
    return json.dumps({
        "sources": None if grant.sources is None else sorted(grant.sources),
        "private": grant.private,
        "containers": sorted(grant.containers),
    })


def _load_grant(text: str) -> Grant:
    """Raise ValueError on anything unexpected: a damaged grant must never widen to a default."""
    data = json.loads(text)
    if not isinstance(data, dict) or set(data) != {"sources", "private", "containers"}:
        raise ValueError("unexpected grant fields")
    sources, private, containers = data["sources"], data["private"], data["containers"]
    if sources is not None and not _is_strings(sources):
        raise ValueError("unexpected grant sources")
    if not isinstance(private, bool) or not _is_strings(containers):
        raise ValueError("unexpected grant values")
    return Grant(None if sources is None else frozenset(sources), private, frozenset(containers))


def _is_strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


class AgentTokens:
    """Tokens are random, shown once, and stored only as a hash bound to this server's id."""

    def __init__(self, path: Path, server_id: str, clock: Callable[[], datetime] = utc_now) -> None:
        if not server_id:
            raise ValueError("server_id is required")
        self._path = path
        self._server_id = server_id
        self._clock = clock
        self._revocation_callbacks: list[Callable[[str], None] | weakref.WeakMethod] = []
        with self._db() as db:
            db.execute(SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        # A connection per call keeps this safe across the server's worker threads.
        with closing(sqlite3.connect(self._path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _hash(self, token: str) -> str:
        return hmac.new(self._server_id.encode(), token.encode(), hashlib.sha256).hexdigest()

    def issue(self, person_id: str, name: str, grant: Grant = Grant(),
              ttl: timedelta = DEFAULT_TTL) -> tuple[Agent, str]:
        if not timedelta(0) < ttl <= MAX_TTL:
            raise ValueError(f"A token must last between 1 and {MAX_TTL.days} days")
        now = self._clock()
        agent = Agent("agent_" + secrets.token_hex(4), person_id, name, grant, now, now + ttl)
        token = PREFIX + secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute(
                "INSERT INTO auth_agents VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (agent.id, person_id, name, self._hash(token), _dump_grant(grant),
                 now.timestamp(), agent.expires_at.timestamp()))
        return agent, token

    def verify(self, token: str) -> Agent | None:
        if not token.startswith(PREFIX) or len(token) > 200:
            return None
        with self._db() as db:
            row = db.execute("SELECT * FROM auth_agents WHERE token_hash = ?",
                             (self._hash(token),)).fetchone()
        if row is None:
            return None
        try:
            agent = _agent(row)
        except ValueError:
            return None
        return agent if agent.state(self._clock()) == "active" else None

    def revoke(self, agent_id: str) -> bool:
        with self._db() as db:
            done = db.execute("UPDATE auth_agents SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                              (self._clock().timestamp(), agent_id))
            revoked = done.rowcount == 1
        if revoked:
            live = []
            for registered in self._revocation_callbacks:
                callback = registered() if isinstance(registered, weakref.WeakMethod) else registered
                if callback is not None:
                    callback(agent_id)
                    live.append(registered)
            self._revocation_callbacks = live
        return revoked

    def on_revoke(self, callback: Callable[[str], None]) -> None:
        """Call `callback` after a token is revoked in this process."""
        if getattr(callback, "__self__", None) is not None:
            self._revocation_callbacks.append(weakref.WeakMethod(callback))
        else:
            self._revocation_callbacks.append(callback)

    def list(self) -> list[Agent]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM auth_agents ORDER BY created_at, id").fetchall()
        return [_agent(row) for row in rows]


def _agent(row: sqlite3.Row) -> Agent:
    revoked = row["revoked_at"]
    return Agent(row["id"], row["person_id"], row["name"], _load_grant(row["grant_json"]),
                 datetime.fromtimestamp(row["created_at"], UTC),
                 datetime.fromtimestamp(row["expires_at"], UTC),
                 None if revoked is None else datetime.fromtimestamp(revoked, UTC))
