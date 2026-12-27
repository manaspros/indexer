import json
import sys

import pytest

from indexer.evals.claude import (
    CallFailure,
    ClaudeCode,
    LimitReached,
    Server,
    SetupFailure,
    environment,
    parse_stream,
)
from indexer.evals.machine import Load

SERVER = Server("http://127.0.0.1:1/mcp", "secret-token", ("search_context",))
TOOL = "mcp__company__search_context"


def stream(*, tools=(TOOL,), calls=((TOOL, "found", False),), result=None, extra=()):
    events = [{"type": "system", "subtype": "init", "tools": ["StructuredOutput", *tools]}, *extra]
    for n, (name, output, error) in enumerate(calls):
        events.append(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": f"t{n}", "name": name, "input": {"queries": ["x"]}}
                    ]
                },
            }
        )
        events.append(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"t{n}",
                            "is_error": error,
                            "content": [{"type": "text", "text": output}],
                        }
                    ]
                },
            }
        )
    if result is not False:
        events.append(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 3,
                "structured_output": {"answer": "a"},
                "total_cost_usd": 0.5,
                "usage": {
                    "input_tokens": 1,
                    "cache_read_input_tokens": 2,
                    "cache_creation_input_tokens": 3,
                    "output_tokens": 4,
                },
            }
            | (result or {})
        )
    return [json.dumps(e) for e in events]


def test_reads_the_answer_calls_and_cost():
    reply = parse_stream(["not json", *stream()], SERVER)
    assert reply.output == {"answer": "a"} and reply.cost_usd == 0.5
    assert reply.usage == {"input": 1, "cache_read": 2, "cache_write": 3, "output": 4}
    [call] = reply.calls
    assert (call.name, call.output, call.error) == ("search_context", "found", False)


def test_no_tools_is_a_setup_failure_not_an_answer():
    with pytest.raises(SetupFailure):
        parse_stream(stream(tools=(), calls=()), SERVER)
    with pytest.raises(SetupFailure):
        parse_stream(stream(calls=((TOOL, "connection refused", True),)), SERVER)


def test_an_agent_that_chose_not_to_search_is_a_real_answer():
    assert parse_stream(stream(calls=()), SERVER).calls == ()


def test_one_failed_call_among_good_ones_is_a_real_answer():
    calls = ((TOOL, "bad argument", True), (TOOL, "found", False))
    assert [c.error for c in parse_stream(stream(calls=calls), SERVER).calls] == [True, False]


def test_a_late_connection_that_then_worked_is_a_real_answer():
    assert parse_stream(stream(tools=()), SERVER).output == {"answer": "a"}


def test_broken_sessions_are_failures():
    with pytest.raises(CallFailure):
        parse_stream(stream(result=False), SERVER)
    with pytest.raises(CallFailure):
        parse_stream(stream(result={"structured_output": None}), SERVER)


def test_usage_limits_are_told_apart():
    limit = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}
    with pytest.raises(LimitReached):
        parse_stream(stream(extra=(limit,), result={"is_error": True, "structured_output": None}), SERVER)


def test_the_parent_session_does_not_leak_into_the_model():
    env = environment(
        {
            "PATH": "p",
            "CLAUDE_CODE_EFFORT_LEVEL": "max",
            "ORCA_TERMINAL_HANDLE": "t",
            "CLAUDE_CODE_OAUTH_TOKEN": "k",
            "CLAUDECODE": "1",
        }
    )
    assert env["PATH"] == "p" and env["CLAUDE_CODE_OAUTH_TOKEN"] == "k"
    assert not {"CLAUDE_CODE_EFFORT_LEVEL", "ORCA_TERMINAL_HANDLE", "CLAUDECODE"} & env.keys()


def test_runs_a_real_process_and_keeps_the_token_off_the_command_line(tmp_path):
    script = tmp_path / "fake.py"
    script.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "assert 'secret-token' not in ' '.join(args)\n"
        "config = json.load(open(args[args.index('--mcp-config') + 1]))\n"
        "assert config['mcpServers']['company']['headers']['Authorization'] == 'Bearer secret-token'\n"
        "assert sys.stdin.read() == 'question'\n"
        f"print({chr(10).join(stream())!r})\n",
        "utf-8",
    )
    command = tmp_path / ("claude.cmd" if sys.platform == "win32" else "claude")
    if sys.platform == "win32":
        command.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        command.chmod(0o755)
    reply = ClaudeCode(str(command), timeout=60).ask("question", "system", {"type": "object"}, "m", SERVER)
    assert reply.output == {"answer": "a"} and reply.seconds >= 0     # rounded


def test_machine_load_is_a_share():
    load = Load()
    sum(range(3_000_000))
    value = load.read()
    assert value is None or 0 <= value <= 1


def test_a_server_that_stopped_answering_fails_the_session():
    def session(second, error):
        return stream(calls=((TOOL, "fine", False), (TOOL, second, error)))

    with pytest.raises(CallFailure, match="stopped answering") as caught:
        parse_stream(session("MCP error -32000: Connection closed", True), SERVER)
    assert caught.value.cost_usd > 0 and caught.value.calls[0].output == "fine"
    assert len(parse_stream(session("No readable source has this ref", True), SERVER).calls) == 2
    assert len(parse_stream(session("a page about ECONNREFUSED", False), SERVER).calls) == 2


def test_a_usage_limit_says_when_it_resets():
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 123}}
    lines = [json.dumps(event)]
    with pytest.raises(LimitReached) as caught:
        parse_stream(lines)
    assert caught.value.resets_at == 123
