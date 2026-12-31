"""Who searched and read what, for the person who runs the server. Read it with `indexer audit`.

It holds ids and what was asked for: never source text, tokens or keys. It is its own file, so that no
agent tool or web route can reach it through the index.

Writing never fails a call. A search answers from what its caller may already read, so a lost record leaks
nothing, while failing closed would let a full disk stop everyone's work. The failure is logged as an error.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Config

log = logging.getLogger("indexer.audit")

# Anyone who can reach the server can be refused, and a refused caller can keep calling, so those records
# are limited.
REFUSALS_A_MINUTE = 60
_LONGEST = 1000
_TEXT = ("queries", "exact", "question")    # left out when audit_queries is off
_ASKED = (*_TEXT, "ref", "entity")          # nothing else of a request is ever stored
# Keys people paste by mistake, by the prefixes of this server and the services around it.
# Matched wherever they start, since encoded text can run into a key. Only `sk-` also ends ordinary words.
_KEY = re.compile(r"(?:idx_|gh[pousr]_|github_pat_|lin_api_|lin_oauth_|xox[a-z]-|xapp-|AIza|gsk_"
                  r"|(?<![A-Za-z0-9])sk-)[A-Za-z0-9_\-]{8,}")
_WRITING = threading.Lock()     # many writers waiting on SQLite's own lock can time out
_SCHEMA = """CREATE TABLE IF NOT EXISTS audit(
    id INTEGER PRIMARY KEY, at REAL NOT NULL, agent TEXT, person TEXT, tool TEXT NOT NULL,
    asked TEXT, returned TEXT NOT NULL, outcome TEXT NOT NULL)"""


def path(config: Config) -> Path:
    return config.home / "audit.db"


class Audit:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._refusals: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def refused(self, tool: str, agent: str | None = None, person: str | None = None) -> None:
        """A sign-in or a call without a valid token. What it asked for is not kept."""
        # Sign-ins have their own limit, so that other refused calls cannot hide them.
        if self._room("sign_in" if tool == "sign_in" else "call"):
            self.record(tool, agent, person, None, None, "refused")

    def limited(self, tool: str, agent: str, person: str, asked: Mapping[str, Any] | None) -> None:
        """A call over the rate limit. Each agent's are limited."""
        if self._room(f"agent {agent}"):
            self.record(tool, agent, person, asked, None, "refused")

    def _room(self, kind: str) -> bool:
        now = time.monotonic()
        with self._lock:
            times = self._refusals.setdefault(kind, deque())
            while times and times[0] <= now - 60:
                times.popleft()
            if len(times) >= REFUSALS_A_MINUTE:
                return False
            times.append(now)
            return True

    def record(self, tool: str, agent: str | None, person: str | None, asked: Mapping[str, Any] | None,
               result: object, outcome: str) -> None:
        """`asked` is the request's arguments and `result` the reply. Only chosen parts of each are kept."""
        if not self._config.audit_log:
            return
        try:
            returned = _returned(result)
            kept = _asked(asked or {}, self._config.audit_queries, returned)
            with _WRITING, _open(self._config) as db:
                db.execute("INSERT INTO audit VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)",
                           (time.time(), agent, person, tool, json.dumps(kept) if kept else None,
                            json.dumps(returned), outcome))
        except Exception as error:
            # Only the kind of error: its message could quote what was asked.
            log.error("could not write the audit log, so this call is not in it: %s", type(error).__name__)


def read(config: Config, person: str | None = None, agent: str | None = None,
         since: datetime | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    """The newest `limit` records that match, oldest first."""
    if not path(config).exists():
        return []
    with _open(config) as db:
        rows = db.execute(
            "SELECT at, agent, person, tool, asked, returned, outcome FROM audit "
            "WHERE (?1 IS NULL OR person = ?1) AND (?2 IS NULL OR agent = ?2) AND at >= ?3 "
            "ORDER BY id DESC LIMIT ?4",
            (person, agent, since.timestamp() if since else 0, -1 if limit is None else limit)).fetchall()
    return [{"time": datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "agent": agent,
             "person": person, "tool": tool, "asked": json.loads(asked) if asked else None,
             "returned": json.loads(returned), "outcome": outcome}
            for at, agent, person, tool, asked, returned, outcome in reversed(rows)]


@contextmanager
def _open(config: Config) -> Iterator[sqlite3.Connection]:
    """One transaction on the file, with records past their time already deleted."""
    file = path(config)
    # Owner only, as the index is: the home folder is restricted and new files in it inherit that. The
    # mode covers other systems. Not `restrict`: it fails in the bare environment MCP clients start us in.
    if not file.exists():
        os.close(os.open(file, os.O_WRONLY | os.O_CREAT, 0o600))
    with closing(sqlite3.connect(file, timeout=10)) as db, db:
        db.execute("PRAGMA secure_delete = ON")     # deleted queries do not stay in the file
        db.execute(_SCHEMA)
        db.execute("CREATE INDEX IF NOT EXISTS audit_at ON audit(at)")
        db.execute("DELETE FROM audit WHERE at < ?", (time.time() - config.audit_days * 86400,))
        yield db


def _asked(arguments: Mapping[str, Any], with_text: bool, returned: list[str] = ()) -> dict[str, Any]:
    def safe(value: str) -> str:
        return _KEY.sub("[removed]", value)[:_LONGEST]

    kept: dict[str, Any] = {}
    for name in _ASKED:
        value = arguments.get(name)
        if not value or (name in _TEXT and not with_text):
            continue
        # A ref or entity is free text too: without query text, only a ref the call returned is kept.
        if not with_text and value not in returned:
            continue
        if isinstance(value, str):
            kept[name] = safe(value)
        elif isinstance(value, list):
            kept[name] = [safe(v) for v in value[:5] if isinstance(v, str)]
    return kept


def _returned(result: object) -> list[str]:
    """The ids of the items in a reply. Nothing else of it is looked at."""
    if not isinstance(result, dict):
        return []
    entity = result.get("entity")
    rows = [entity, *(entity.get("links", ()) if entity else ())]
    for name in ("results", "parts", "candidates", "events", "citations"):
        rows += result.get(name) or ()
    return list(dict.fromkeys(row["ref"] for row in rows if row and row.get("ref")))
