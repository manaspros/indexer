"""Headless Claude Code as the model, for answering and for judging.

The search server sometimes had not connected when the agent's first turn began, so the agent answered with
no tools. Four things prevent that being scored: the server is one long-lived HTTP process that has already
answered a real client; Claude Code is told to wait for it and to load its tools up front; the first event
must list the tools; and a session without them raises SetupFailure, which is retried and never scored.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .machine import Load

SERVER = "company"
PREFIX = f"mcp__{SERVER}__"
CONNECT_MS = 120_000


class CallFailure(Exception):
    """This call produced no usable reply. Nothing about the arm can be concluded from it."""

    calls: tuple[ToolCall, ...] = ()  # what the tools had already sent, so it is still checked for leaks
    cost_usd: float = 0.0


class SetupFailure(CallFailure):
    """The agent never had working search tools."""


class LimitReached(CallFailure):
    """The account's usage limit is reached. More calls would fail until `resets_at` (Unix time)."""

    resets_at: float | None = None


@dataclass(frozen=True)
class Server:
    url: str
    token: str
    tools: tuple[str, ...]


@dataclass(frozen=True)
class ToolCall:
    name: str
    input: dict[str, Any]
    output: str
    error: bool


@dataclass(frozen=True)
class Reply:
    output: dict[str, Any]
    calls: tuple[ToolCall, ...] = ()
    usage: dict[str, int] = field(default_factory=dict)
    cost_usd: float = 0.0
    turns: int = 1
    seconds: float = 0.0
    load: float | None = None


class Model(Protocol):
    def ask(
        self, prompt: str, system: str, schema: Mapping[str, Any], model: str, server: Server | None = None
    ) -> Reply: ...


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or () if isinstance(part, dict))


# How a tool call reads when the server could not be reached, as opposed to when it refused.
_UNREACHABLE = re.compile(
    r"ECONN|connection (closed|error|refused|reset)|fetch failed|not connected"
    r"|socket hang up|timed out|-32000",
    re.IGNORECASE,
)


def parse_stream(lines: Iterable[str], needs: Server | None = None) -> Reply:
    """Read Claude Code's stream-json events. Raises CallFailure unless the session worked and finished."""
    calls: list[ToolCall] = []
    result: dict[str, Any] = {}
    try:
        return _parse(lines, needs, calls, result)
    except CallFailure as failure:
        failure.calls, failure.cost_usd = tuple(calls), result.get("total_cost_usd") or 0.0
        raise


def _parse(
    lines: Iterable[str], needs: Server | None, calls: list[ToolCall], result: dict[str, Any]
) -> Reply:
    offered: list[str] | None = None
    started: dict[str, dict[str, Any]] = {}
    limited, resets_at = False, None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            offered = event.get("tools", [])
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info", {})
            limited, resets_at = info.get("status") == "rejected", info.get("resetsAt")
        elif kind == "result":
            result |= event
        elif kind in ("assistant", "user"):
            content = event.get("message", {}).get("content")
            for part in content if isinstance(content, list) else ():
                if part.get("type") == "tool_use" and part["name"].startswith(PREFIX):
                    started[part["id"]] = part
                elif part.get("type") == "tool_result" and part.get("tool_use_id") in started:
                    use = started.pop(part["tool_use_id"])
                    calls.append(
                        ToolCall(
                            use["name"].removeprefix(PREFIX),
                            use["input"],
                            _text(part.get("content")),
                            bool(part.get("is_error")),
                        )
                    )

    if needs is not None:
        worked = any(not c.error for c in calls)
        missing = {PREFIX + t for t in needs.tools} - set(offered or ())
        if missing and not worked:
            raise SetupFailure("the search tools were not connected")
        if calls and not worked:
            raise SetupFailure(f"every tool call failed: {calls[0].output[:200]}")
        if any(c.error and _UNREACHABLE.search(c.output) for c in calls):
            raise CallFailure("the search server stopped answering during the session")
    if not result:
        raise _stopped("the session ended without a result", limited, resets_at)
    output = result.get("structured_output")
    if result.get("is_error") or not isinstance(output, dict):
        message = f"{result.get('subtype')}: {str(result.get('result'))[:300]}"
        reached = limited or "limit reached" in message.lower() or "hit your limit" in message.lower()
        raise _stopped(message, reached, resets_at)
    used = result.get("usage") or {}
    return Reply(
        output,
        tuple(calls),
        {
            "input": used.get("input_tokens", 0),
            "cache_read": used.get("cache_read_input_tokens", 0),
            "cache_write": used.get("cache_creation_input_tokens", 0),
            "output": used.get("output_tokens", 0),
        },
        result.get("total_cost_usd") or 0.0,
        result.get("num_turns") or 1,
    )


def _stopped(message: str, limited: bool, resets_at: float | None) -> CallFailure:
    if not limited:
        return CallFailure(message)
    failure = LimitReached(message)
    failure.resets_at = resets_at
    return failure


def mcp_config(server: Server) -> dict[str, Any]:
    return {
        "mcpServers": {
            SERVER: {
                "type": "http",
                "url": server.url,
                "alwaysLoad": True,
                "timeout": CONNECT_MS,
                "headers": {"Authorization": f"Bearer {server.token}"},
            }
        }
    }


def environment(base: Mapping[str, str]) -> dict[str, str]:
    """Drops the settings of any agent session this runs inside, which would otherwise change the results."""
    keep = {
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_GIT_BASH_PATH",
        "CLAUDE_CONFIG_DIR",
    }
    env = {
        k: v
        for k, v in base.items()
        if k in keep or not k.upper().startswith(("CLAUDE", "ORCA_", "INDEXER_", "MCP_"))
    }
    return env | {
        # A prompt is used again within seconds or never, and an hour in the cache costs more to write.
        "FORCE_PROMPT_CACHING_5M": "1",
        "MCP_CONNECTION_NONBLOCKING": "0",
        "MCP_CONNECT_TIMEOUT_MS": str(CONNECT_MS),
        "MCP_TIMEOUT": str(CONNECT_MS),
        "CLAUDE_CODE_MCP_STARTUP_WAIT_MS": str(CONNECT_MS),
        "MAX_MCP_OUTPUT_TOKENS": "100000",
        "ENABLE_TOOL_SEARCH": "false",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    }


class ClaudeCode:
    def __init__(self, command: str = "claude", timeout: float = 1200) -> None:
        self._command, self._timeout = command, timeout

    def version(self) -> str:
        done = subprocess.run([self._command, "--version"], capture_output=True, text=True, timeout=120)
        return done.stdout.strip()

    def ask(
        self, prompt: str, system: str, schema: Mapping[str, Any], model: str, server: Server | None = None
    ) -> Reply:
        command = [
            self._command,
            "-p",
            "--model",
            model,
            "--output-format",
            "stream-json",
            "--verbose",
            "--json-schema",
            json.dumps(schema),
            "--system-prompt",
            system,
            "--no-session-persistence",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--tools",
            "",
        ]
        # An empty working folder, so nothing on this machine reaches the model. It also holds the token
        # for as long as the call lasts.
        with tempfile.TemporaryDirectory(prefix="indexer-eval-", ignore_cleanup_errors=True) as folder:
            if server is not None:
                config = Path(folder) / "mcp.json"
                config.write_text(json.dumps(mcp_config(server)), "utf-8")
                command += [
                    "--mcp-config",
                    str(config),
                    "--allowedTools",
                    ",".join(PREFIX + t for t in server.tools),
                ]
            load, start = Load(), time.monotonic()
            try:
                done = subprocess.run(
                    command,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=folder,
                    env=environment(os.environ),
                    timeout=self._timeout,
                )
            except subprocess.TimeoutExpired:
                raise CallFailure(f"no reply in {self._timeout:.0f} seconds") from None
            seconds, busy = time.monotonic() - start, load.read()
        try:
            reply = parse_stream(done.stdout.splitlines(), server)
        except CallFailure as failure:
            if not done.stdout.strip():
                raise CallFailure(f"exit {done.returncode}: {done.stderr.strip()[-300:]}") from None
            raise failure
        return Reply(
            reply.output, reply.calls, reply.usage, reply.cost_usd, reply.turns, round(seconds, 1), busy
        )
