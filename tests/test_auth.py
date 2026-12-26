import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from indexer.auth import AgentTokens
from indexer.models import Grant

NOW = datetime(2026, 12, 26, 9, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def tokens(tmp_path, clock):
    return AgentTokens(tmp_path / "index.db", server_id="server-a", clock=clock)


def test_token_resolves_to_its_person_and_grant(tokens):
    grant = Grant(sources=frozenset({"github"}), containers=frozenset({"slack:channel:C1"}))
    agent, token = tokens.issue("person:1", "Claude Code", grant)
    found = tokens.verify(token)
    assert found == agent
    assert found.caller().person_id == "person:1"
    assert found.caller().grant == grant


def test_default_grant_excludes_private_containers(tokens):
    agent, _ = tokens.issue("person:1", "Claude Code")
    assert agent.grant.private is False
    assert agent.grant.containers == frozenset()


def test_an_explicitly_empty_source_grant_stays_empty(tokens):
    _, token = tokens.issue("person:1", "x", Grant(sources=frozenset()))
    assert tokens.verify(token).grant.sources == frozenset()


def test_plain_token_is_not_stored(tokens, tmp_path):
    _, token = tokens.issue("person:1", "Claude Code")
    raw = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    assert token.encode() not in raw
    assert token.split("_", 1)[1].encode() not in raw


@pytest.mark.parametrize("bad", [
    "", "idx_", "idx_nope", "ghp_someoneelsestoken", "idx_" + "é" * 43, "x" * 10_000,
])
def test_unknown_tokens_are_rejected(tokens, bad):
    tokens.issue("person:1", "Claude Code")
    assert tokens.verify(bad) is None


def test_revoked_token_stops_working_at_once(tokens):
    agent, token = tokens.issue("person:1", "Claude Code")
    assert tokens.revoke(agent.id) is True
    assert tokens.verify(token) is None
    assert tokens.revoke(agent.id) is False


def test_expired_token_is_rejected(tokens, clock):
    _, token = tokens.issue("person:1", "Claude Code", ttl=timedelta(days=1))
    clock.now += timedelta(days=1)
    assert tokens.verify(token) is None


def test_lifetime_must_be_positive_and_bounded(tokens):
    for days in (0, -1, 366):
        with pytest.raises(ValueError):
            tokens.issue("person:1", "x", ttl=timedelta(days=days))


def test_token_from_another_server_is_rejected_even_with_a_copied_database(tokens, tmp_path, clock):
    _, token = tokens.issue("person:1", "Claude Code")
    other = AgentTokens(tmp_path / "index.db", server_id="server-b", clock=clock)
    assert other.verify(token) is None


def test_unreadable_grant_gives_no_access(tokens, tmp_path):
    _, token = tokens.issue("person:1", "Claude Code")
    for broken in ("{}", "not json", '{"sources": "github", "private": false, "containers": []}',
                   '{"sources": null, "private": "false", "containers": []}'):
        with closing(sqlite3.connect(tmp_path / "index.db")) as db, db:
            db.execute("UPDATE auth_agents SET grant_json = ?", (broken,))
        assert tokens.verify(token) is None


def test_list_shows_state_but_no_secret(tokens, clock):
    agent, token = tokens.issue("person:1", "Claude Code", ttl=timedelta(days=1))
    assert [(a.id, a.state(clock())) for a in tokens.list()] == [(agent.id, "active")]
    assert token not in repr(tokens.list())
    clock.now += timedelta(days=2)
    assert tokens.list()[0].state(clock()) == "expired"
    tokens.revoke(agent.id)
    assert tokens.list()[0].state(clock()) == "revoked"
