"""Two people ask the same question and get different answers. Needs no accounts or tokens.

    uv run python examples/demo.py

The company is invented. The store, the access rules, the search and the MCP server are the real ones.
"""
from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
from mcp import Client

from indexer.app import App, build
from indexer.auth import AgentTokens
from indexer.config import Config
from indexer.models import Acl, Container, Grant, Item, Principal, SyncBatch
from indexer.server import token_session

QUESTION = "Why did the billing cutover move?"
ASHA, BEN = "slack:user:U1", "slack:user:U2"
OPEN, PRIVATE = "slack:channel:C1", "slack:channel:C2"
MESSAGES = {
    "slack:msg:C1/1": (OPEN, BEN, "The billing cutover moved from 30 September to 15 November."),
    "slack:msg:C2/1": (PRIVATE, ASHA, "Billing cutover: we move it because the Acme contract is not signed."),
}


def company() -> SyncBatch:
    """What a connector would send: people, channels with their readers, and messages."""
    now = datetime.now(UTC)
    then = now - timedelta(days=2)
    return SyncBatch(
        "slack", now,
        principals=[Principal(ASHA, "slack", "user", "Asha", "asha@example.com", email_verified=True),
                    Principal(BEN, "slack", "user", "Ben", "ben@example.com", email_verified=True)],
        containers=[Container(OPEN, "slack", "channel", "billing", Acl("members", frozenset(), now)),
                    Container(PRIVATE, "slack", "channel", "leads",
                              Acl("restricted", frozenset({ASHA}), now))],
        items=[Item(id, "slack", channel, "message", text[:40], text, then, then, author)
               for id, (channel, author, text) in MESSAGES.items()])


async def ask(app: App, tokens: AgentTokens, person_id: str) -> list[dict]:
    """The same call an MCP client such as Claude Code makes, for an agent that acts for this person."""
    _, token = tokens.issue(person_id, "demo agent", Grant(private=True))
    async with Client(app.server(token_session(tokens, lambda: token))) as client:
        reply = await client.call_tool("search_context", {"queries": [QUESTION]})
    return reply.structured_content["results"]


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        config = Config(Path(folder), server_id="demo")
        app = build(config)
        try:
            app.store.apply(company())
            tokens = AgentTokens(config.db_path, "demo")
            print(f"Question: {QUESTION}")
            for name in ("Asha", "Ben"):
                person = app.store.add_person(name, f"{name.lower()}@example.com")
                results = anyio.run(ask, app, tokens, person)
                print(f"\n{name}'s agent gets {len(results)} result{'s' if len(results) != 1 else ''}:")
                for result in results:
                    print(f"  {result['container']:<10} {result['text']}")
        finally:
            app.close()


if __name__ == "__main__":
    main()
