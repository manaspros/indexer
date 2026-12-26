"""The benchmark's own MCP client, for searches that run without a model and for checking the server is up."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from .claude import CallFailure, SetupFailure

Call = Callable[[str, dict[str, Any]], dict[str, Any]]
QUERY_LIMIT, QUERIES = 500, 3  # what search_context accepts


async def _with_client(url: str, token: str, work: Callable[[Client], Any]) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        httpx2.AsyncClient(headers=headers, timeout=300) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        return await work(client)


def caller(url: str, token: str) -> Call:
    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            result = asyncio.run(_with_client(url, token, lambda c: c.call_tool(name, arguments)))
        except Exception as error:
            raise SetupFailure(f"{name} could not be called: {type(error).__name__}") from error
        if result.is_error:
            raise CallFailure(f"{name} failed: {result.content[0].text if result.content else ''}"[:300])
        return result.structured_content or json.loads(result.content[0].text)

    return call


def wait_until_ready(
    url: str,
    token: str,
    tools: tuple[str, ...],
    seconds: float = 120,
    alive: Callable[[], bool] = lambda: True,
) -> None:
    """Return once a real client has connected and seen every tool."""
    end, last = time.monotonic() + seconds, "no attempt"
    while time.monotonic() < end and alive():
        try:
            listed = asyncio.run(_with_client(url, token, lambda c: c.list_tools()))
            missing = set(tools) - {t.name for t in listed.tools}
            if not missing:
                return
            last = f"missing tools: {', '.join(sorted(missing))}"
        except Exception as error:
            last = type(error).__name__
        time.sleep(0.5)
    raise SetupFailure(f"the search server is not ready: {last}")


def as_queries(text: str) -> list[str]:
    """The question as it is, cut between words into the pieces one search accepts."""
    pieces, piece = [], ""
    for word in text.split():
        word = word[:QUERY_LIMIT]
        if len(piece) + len(word) + 1 > QUERY_LIMIT:
            pieces.append(piece)
            piece = word
        else:
            piece = f"{piece} {word}".strip()
    return [*pieces, piece][:QUERIES]


def ranking(call: Call, question: str, documents: int) -> list[str]:
    """Refs in rank order for one search with the question, paged until enough different ones appear."""
    refs: dict[str, None] = {}
    offset: int | None = 0
    while offset is not None and offset <= 1000 and len(refs) < documents:
        page = call("search_context", {"queries": as_queries(question), "limit": 25, "offset": offset})
        refs |= dict.fromkeys(r["ref"] for r in page.get("results", ()))
        offset = page.get("next_offset")  # empty fields may be left out
    return list(refs)[:documents]


def read_text(call: Call, ref: str) -> str:
    source = call("read_source", {"ref": ref, "lines": 400})
    return "\n\n".join(
        f"{p.get('title', '')} (updated {p.get('updated', 'unknown')})\n{p.get('text', '')}"
        for p in source["parts"]
    )
