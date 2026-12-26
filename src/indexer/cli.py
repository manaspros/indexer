"""The command line, for the person who runs the server. It alone may manage people and tokens."""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .auth import AgentTokens
from .config import SOURCES, Config, ConfigError, Secret, default_home, readable_by_others
from .models import Grant
from .server import LOOPBACK, build_server, http_app, token_session
from .sync import Scheduler, describe_error

AGENT_ID = re.compile(r"agent_[0-9a-f]+")


# Putting the parts together. Imports are local, so one missing optional part does not break the rest.

def open_store(config: Config) -> Any:
    from .knowledge import extract_refs
    from .lexical import ScopedBM25
    from .store import SqliteStore
    indexes: list[Any] = [ScopedBM25()]
    if config.semantic_search:
        indexes.append(_dense(config))
    return SqliteStore(config.db_path, indexes, config.admin_rules, extract_refs,
                       max_age_restricted=config.max_age_restricted, max_age_members=config.max_age_members)


def open_searcher(config: Config, store: Any) -> tuple[Any, Callable[[int], int] | None]:
    """The search pipeline, and the function that embeds waiting text when semantic search is on."""
    from .lexical import ScopedBM25
    from .rank import SearchPipeline
    dense = _dense(config) if config.semantic_search else None
    return SearchPipeline(store, ScopedBM25(), dense), dense.embed_pending if dense else None


_DENSE: dict[Path, Any] = {}


def _dense(config: Config) -> Any:
    from .dense import ExactDense
    from .models_local import FastEmbedEmbedder
    if config.db_path not in _DENSE:            # loading the model is slow, so once per process
        _DENSE[config.db_path] = ExactDense(FastEmbedEmbedder(), config.db_path)
    return _DENSE[config.db_path]


def make_connector(config: Config, source: str, secret: Secret) -> Any:
    if source == "github":
        from .connectors.github import GitHubConnector
        return GitHubConnector(secret.reveal(), include=config.github_include)
    if source == "linear":
        from .connectors.linear import LinearConnector
        return LinearConnector(secret.reveal())
    from .connectors.slack import SlackConnector
    app = config.secret("slack_app")
    return SlackConnector(secret.reveal(), app_token=app.reveal() if app else None,
                          direct_messages=config.slack_direct_messages)


def show_text() -> dict[str, Any]:
    from .connectors.slack import show_channels
    return {"slack": show_channels}


def open_glossary(config: Config) -> Any:
    path = config.home / "terms.json"
    if not path.exists():
        return None
    from .ontology import load_terms
    return load_terms(path)


def make_scheduler(config: Config, store: Any,
                   embed_pending: Callable[[int], int] | None = None) -> Scheduler:
    def factory(source: str) -> Callable[[], Any]:
        def build() -> Any:
            secret = config.secret(source)
            if secret is None:
                raise ConfigError(f"No token for {source}")
            return make_connector(config, source, secret)
        return build
    factories = {source: factory(source) for source in config.enabled_sources()}
    listening = {"slack"} & set(factories) if config.secret("slack_app") else set()
    return Scheduler(
        config.db_path, store, factories, listen=listening, embed_pending=embed_pending,
        content_every=timedelta(minutes=config.content_minutes),
        access_every=timedelta(minutes=config.access_minutes),
        max_age_restricted=config.max_age_restricted, max_age_members=config.max_age_members)


# Commands. Each returns an exit code.

def cmd_init(args: argparse.Namespace) -> int:
    config = Config.create(args.home)
    with closing(open_store(config)) as store:
        if args.email and store.person_for_email(args.email) is None:
            store.add_person(args.name or args.email, args.email)
            print(f"Added {args.email}.")
    AgentTokens(config.db_path, config.server_id)
    print(f"Settings and index are in {config.home}\nNext: indexer connect github   (or linear, slack)")
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    config, source = Config.load(args.home), args.source
    if args.include:
        if source != "github":
            raise ConfigError("--include is only for github")
        config.github_include = frozenset(args.include)
    if args.direct_messages:
        if source != "slack":
            raise ConfigError("--direct-messages is only for slack")
        config.slack_direct_messages = True
    given = {source: _ask_secret(config, source, f"{source} token")}
    if args.app_token:
        if source != "slack":
            raise ConfigError("--app-token is only for slack")
        given["slack_app"] = _ask_secret(config, "slack_app", "Slack app-level token (xapp-...)")
    if not args.no_check:
        try:
            next(iter(make_connector(config, source, given[source][0]).access(sweep=False)), None)
        except Exception as error:
            print(f"{source} did not accept this token: {describe_error(error)}. Nothing was saved.",
                  file=sys.stderr)
            return 1
    for name, (secret, from_environment) in given.items():
        if from_environment:
            print(f"Using {config.secret_variable(name)} from the environment. It is not saved.")
        else:
            config.save_secret(name, secret.reveal())
            print(f"Saved to {config.secret_path(name)}, readable only by you.")
    config.sources[source] = True
    config.save()
    print(f"{source} is connected. Next: indexer sync")
    return 0


def _ask_secret(config: Config, name: str, label: str) -> tuple[Secret, bool]:
    if value := os.environ.get(config.secret_variable(name), "").strip():
        return Secret(value), True
    value = (getpass.getpass(f"{label}: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not value:
        raise ConfigError(f"No token given. Type it when asked, pipe it in, or set "
                          f"{config.secret_variable(name)}.")
    return Secret(value), False


def cmd_sync(args: argparse.Namespace) -> int:
    config = Config.load(args.home)
    if not config.enabled_sources():
        raise ConfigError("No source is connected. Run `indexer connect github` first.")
    if args.source and args.source not in config.enabled_sources():
        raise ConfigError(f"{args.source} is not connected. Run `indexer connect {args.source}` first.")
    with closing(open_store(config)) as store:
        scheduler = make_scheduler(config, store, open_searcher(config, store)[1])
        done = scheduler.run_once(args.source, sweep=args.full)
        for job in scheduler.status():
            if job.last_error:
                print(f"{job.source} {job.kind} failed: {job.last_error}")
    print("Up to date." if done else "Some work failed or is already running in another process. "
          "See `indexer status`.")
    return 0 if done else 1


def _status(config: Config, scheduler: Scheduler) -> dict[str, Any]:
    def when(at: datetime | None) -> str | None:
        return at.isoformat(timespec="seconds") if at else None
    sources: dict[str, Any] = {
        source: {"hidden": scheduler.hidden(source), "jobs": {}} for source in config.enabled_sources()}
    for job in scheduler.status():
        sources.setdefault(job.source, {"jobs": {}})["jobs"][job.kind] = {
            "last_success": when(job.last_success), "last_attempt": when(job.last_attempt),
            "failures": job.failures, "last_error": job.last_error, "next_due": when(job.next_due)}
    return {"home": str(config.home),
            "limits_minutes": {"restricted": config.max_age_restricted_minutes,
                               "members": config.max_age_members_minutes},
            "sources": sources}


def cmd_status(args: argparse.Namespace) -> int:
    config = Config.load(args.home)
    with closing(open_store(config)) as store:
        status = _status(config, make_scheduler(config, store))
    if args.json:
        print(json.dumps(status, indent=2))
        return 0
    limits = status["limits_minutes"]
    print(f"Content is hidden when its access list is older than {limits['restricted']} min "
          f"(private) or {limits['members']} min (open to all members).")
    if not config.enabled_sources():
        print("No source is connected. Run `indexer connect github` first.")
    for source, state in status["sources"].items():
        hidden = [mode for mode, is_hidden in state.get("hidden", {}).items() if is_hidden]
        print(f"\n{source}" + (f"   HIDDEN: {', '.join(hidden)}" if hidden else ""))
        for kind, job in state["jobs"].items():
            line = f"  {kind:<8} last success {job['last_success'] or 'never'}"
            if job["failures"]:
                line += (f"   {job['failures']} failures, last: {job['last_error']}, "
                         f"next try {job['next_due']}")
            print(line)
    return 0


def cmd_people(args: argparse.Namespace) -> int:
    with closing(open_store(Config.load(args.home))) as store:
        if args.action == "list":
            for person in store.people():
                accounts = ", ".join(sorted(person.principals)) or "no accounts linked"
                print(f"{person.id}  {person.name}  {accounts}")
        elif args.action == "add":
            print(store.add_person(args.name, args.email))
        else:
            person_id = _person(store, args.person)
            change = store.link_person if args.action == "link" else store.unlink_person
            change(person_id, args.account)
            print(f"{args.action}ed {args.account}")
    return 0


def _person(store: Any, name: str) -> str:
    if found := store.person_for_email(name):
        return found
    if any(person.id == name for person in store.people()):
        return name
    raise ConfigError(f"Nobody here has the email or id {name}. See `indexer people list`.")


def cmd_agent(args: argparse.Namespace) -> int:
    config = Config.load(args.home)
    tokens = AgentTokens(config.db_path, config.server_id)
    if args.action == "list":
        for agent in tokens.list():
            grant = agent.grant
            sources = "all sources" if grant.sources is None else ", ".join(sorted(grant.sources))
            private = "private included" if grant.private else "no private containers"
            named = f" except {', '.join(sorted(grant.containers))}" if grant.containers else ""
            print(f"{agent.id}  {agent.name}  for {agent.person_id}  {agent.state(datetime.now(UTC))}  "
                  f"until {agent.expires_at:%Y-%m-%d}  {sources}; {private}{named}")
        return 0
    if args.action == "revoke":
        if not tokens.revoke(args.id):
            raise ConfigError(f"No active or expired agent has the id {args.id}. See `indexer agent list`.")
        config.secret_path(args.id).unlink(missing_ok=True)     # args.id is a real agent id here
        print(f"Revoked {args.id}. Its next call will be refused.")
        return 0

    with closing(open_store(config)) as store:
        person_id = _person(store, args.person)
    grant = Grant(frozenset(args.source) if args.source else None, args.private,
                  frozenset(args.container or ()))
    try:
        agent, token = tokens.issue(person_id, args.name, grant, timedelta(days=args.days))
    except ValueError as error:
        raise ConfigError(str(error)) from None
    print(f"Added {agent.id}, acting for {args.person} until {agent.expires_at:%Y-%m-%d}.")
    if not grant.private:
        print("It cannot use private channels, private repositories or direct messages"
              + (", except the ones you named." if grant.containers else ". Add --private to allow them."))
    if args.show:
        print(f"\nToken, shown only now: {token}\n\nIn the client, add an MCP server at "
              f"{config.public_url or f'http://{config.host}:{config.port}'}/mcp\n"
              f"with the header  Authorization: Bearer <token>")
    else:
        config.save_secret(agent.id, token)
        print(f"\nIn a client on this machine, add an MCP server with this command:\n"
              f"  indexer serve --stdio --agent {agent.id}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    config = Config.load(args.home)
    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port
    tokens = AgentTokens(config.db_path, config.server_id)
    only = frozenset(args.only) if args.only else None
    session = None
    if args.stdio:
        def token() -> str | None:
            secret = _agent_secret(config, args.agent)
            return secret.reveal() if secret else None
        session = token_session(tokens, token, only)
        if session() is None:
            raise ConfigError("No valid agent token. Run `indexer agent add NAME --person EMAIL`, then "
                              "`indexer serve --stdio --agent ID`, or set INDEXER_AGENT_TOKEN.")
    elif only or args.agent:
        raise ConfigError("--only and --agent are for --stdio. Over HTTP the token decides.")

    with closing(open_store(config)) as store:
        searcher, embed_pending = open_searcher(config, store)
        options: dict[str, Any] = {"show_text": show_text(), "glossary": open_glossary(config)}
        serve: Callable[[], None]
        if session is not None:
            server = build_server(config, store, searcher, session, **options)
            serve = lambda: run_stdio(server)  # noqa: E731
        else:
            app = http_app(config, store, searcher, tokens, **options)
            serve = lambda: run_http(app, config.host, config.port)  # noqa: E731
        scheduler = None if args.no_sync else make_scheduler(config, store, embed_pending)
        if scheduler:
            scheduler.start()
        try:
            serve()
        finally:
            if scheduler:
                scheduler.stop()
    return 0


def _agent_secret(config: Config, agent_id: str | None) -> Secret | None:
    if agent_id is None:
        return config.secret("agent")
    return config.secret(agent_id) if AGENT_ID.fullmatch(agent_id) else None


def run_stdio(server: Any) -> None:
    server.run("stdio")


def run_http(app: Any, host: str, port: int) -> None:
    import uvicorn
    print(f"Serving on http://{host}:{port}/mcp", file=sys.stderr)
    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False)


def cmd_doctor(args: argparse.Namespace) -> int:
    config = Config.load(args.home)
    problems = 0
    for level, text in _checks(config):
        problems += level == "FAIL"
        print(f"{level:<5} {text}")
    print("\nThis checks the local setup only. It does not contact the sources.")
    return 1 if problems else 0


def _checks(config: Config) -> Iterator[tuple[str, str]]:
    yield "ok", f"settings in {config.path}"
    if readable_by_others(config.home):
        yield "FAIL", f"other users of this machine can read {config.home}, which holds the whole index"
    if config.host in LOOPBACK:
        yield "ok", "serves this machine only"
    elif config.public_url.startswith("https://"):
        yield "warn", f"serves other machines through {config.public_url}; check that the proxy uses https"
    else:
        yield "FAIL", "serves other machines without https: set public_url, or host = \"127.0.0.1\""
    with closing(sqlite3.connect(config.db_path)) as db:
        healthy = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    yield ("ok", "index file is intact") if healthy else ("FAIL", "index file is damaged")

    with closing(open_store(config)) as store:
        scheduler = make_scheduler(config, store)
        people = store.people()
        if not config.enabled_sources():
            yield "FAIL", "no source is connected: run `indexer connect github`"
        for source in config.enabled_sources():
            try:
                has_token = config.secret(source) is not None
            except ConfigError as error:
                yield "FAIL", str(error)
                continue
            if not has_token:
                yield "FAIL", f"{source}: no token. Run `indexer connect {source}`"
            hidden = [mode for mode, is_hidden in scheduler.hidden(source).items() if is_hidden]
            if hidden:
                yield "FAIL", (f"{source}: no access sync within the limit, so this content is hidden: "
                               f"{', '.join(hidden)}. Run `indexer sync`")
            else:
                yield "ok", f"{source}: access lists are fresh"
            if not any(p.startswith(f"{source}:") for person in people for p in person.principals):
                yield "warn", f"{source}: no person has an account here, so nobody can read it"
    if not any(a.state(datetime.now(UTC)) == "active"
               for a in AgentTokens(config.db_path, config.server_id).list()):
        yield "warn", "no active agent: run `indexer agent add NAME --person EMAIL`"


# Arguments

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="indexer", description="Company context for AI agents, limited to "
                                     "what each person can already open.")
    parser.add_argument("--home", type=Path, default=None, help="settings folder (default: ~/.indexer)")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, run: Callable[[argparse.Namespace], int], text: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=text, description=text)
        command.set_defaults(run=run)
        return command

    init = add("init", cmd_init, "Create the settings and an empty index")
    init.add_argument("--name")
    init.add_argument("--email", help="your work email, matched to your verified accounts in each source")

    connect = add("connect", cmd_connect, "Add a source. The token is asked for, piped in, or taken from "
                  "INDEXER_<SOURCE>_TOKEN")
    connect.add_argument("source", choices=SOURCES)
    connect.add_argument("--include", action="append", metavar="OWNER[/REPO]", help="github: only these")
    connect.add_argument("--direct-messages", action="store_true", help="slack: also index direct messages")
    connect.add_argument("--app-token", action="store_true",
                         help="slack: also ask for an app-level token, for events as they happen")
    connect.add_argument("--no-check", action="store_true", help="save without trying the token")

    sync = add("sync", cmd_sync, "Sync now")
    sync.add_argument("source", nargs="?", choices=SOURCES)
    sync.add_argument("--full", action="store_true", help="also look for deletions that were missed")

    status = add("status", cmd_status, "Show each source's last sync and whether its content is hidden")
    status.add_argument("--json", action="store_true")

    people = add("people", cmd_people, "Manage people and their accounts").add_subparsers(
        dest="action", required=True)
    people.add_parser("list")
    person = people.add_parser("add")
    person.add_argument("name")
    person.add_argument("email")
    for action in ("link", "unlink"):
        link = people.add_parser(action)
        link.add_argument("person", help="email or person id")
        link.add_argument("account", help="such as github:user:7")

    agent = add("agent", cmd_agent, "Manage the agents people connect").add_subparsers(
        dest="action", required=True)
    agent.add_parser("list")
    agent.add_parser("revoke").add_argument("id")
    new = agent.add_parser("add")
    new.add_argument("name")
    new.add_argument("--person", required=True, help="email or person id it acts for")
    new.add_argument("--source", action="append", choices=SOURCES, help="allow only these sources")
    new.add_argument("--private", action="store_true", help="allow private channels, repositories and DMs")
    new.add_argument("--container", action="append", help="allow one private container by id")
    new.add_argument("--days", type=int, default=90)
    new.add_argument("--show", action="store_true",
                     help="print the token for a client elsewhere, instead of saving it here")

    serve = add("serve", cmd_serve, "Run the MCP server over HTTP, or --stdio for one local agent")
    serve.add_argument("--stdio", action="store_true")
    serve.add_argument("--agent", help="stdio: the agent id whose saved token to use")
    serve.add_argument("--only", action="append", choices=SOURCES, help="stdio: limit to these sources")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--no-sync", action="store_true", help="another process keeps the index up to date")

    add("doctor", cmd_doctor, "Check the local setup")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    args.home = args.home or default_home()
    # stdout belongs to the MCP client in stdio mode, so logs go to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    for noisy in ("httpx", "httpcore", "mcp", "websockets"):    # they log URLs and headers
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        return args.run(args)
    except ConfigError as error:
        print(error, file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        # Messages can hold tokens, URLs and private names.
        print(f"Unexpected error: {describe_error(error)}. `indexer doctor` checks the setup.",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
