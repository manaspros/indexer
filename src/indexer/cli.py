"""The command line, for the person who runs the server. It alone may manage people and tokens."""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Thread
from typing import Any

from . import audit
from .app import App, build
from .auth import AgentTokens, utc_now
from .config import LOOPBACK, SOURCES, Config, ConfigError, Secret, default_home, readable_by_others
from .models import AccessHealth, Grant
from .ports import Unfinished
from .profiles import describe, estimate, profile_names
from .sync import Scheduler, database_problem, describe_error, forget_jobs, rate_limit

# Results of our own benchmark runs. They come with the source code, not with an installed package.
RUNS = Path(__file__).parents[2] / "docs" / "benchmarks" / "results"
AGENT_ID = re.compile(r"agent_[0-9a-f]+")
NO_CONTAINERS = AccessHealth(0, 0, 0)
OUT_OF_DATE = "their reader lists were not confirmed within the limit"


def make_connector(config: Config, source: str, secret: Secret) -> Any:
    if source == "github":
        from .connectors.github import GitHubConnector
        return GitHubConnector(secret.reveal(), include=config.github_include,
                               base_url=config.github_api)
    if source == "linear":
        from .connectors.linear import LinearConnector
        return LinearConnector(secret.reveal())
    from .connectors.slack import SlackConnector
    app = config.secret("slack_app")
    return SlackConnector(secret.reveal(), app_token=app.reveal() if app else None,
                          direct_messages=config.slack_direct_messages)


def make_scheduler(app: App) -> Scheduler:
    config = app.config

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
        config.db_path, app.store, factories, listen=listening, embed=app.embed, tidy=app.tidy,
        content_every=timedelta(minutes=config.content_minutes),
        access_every=timedelta(minutes=config.access_minutes))


# Commands. Each returns an exit code.

def cmd_init(args: argparse.Namespace) -> int:
    config = Config.create(args.home)
    with closing(build(config)) as app:
        store = app.store
        if args.email and store.person_for_email(args.email) is None:
            _add_person(store, args.name or args.email, args.email)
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
    notes: list[str] = []
    if not args.no_check:
        try:
            connector = make_connector(config, source, given[source][0])
            if check := getattr(connector, "check", None):
                notes = check()
            else:
                next(iter(connector.access(sweep=False)), None)
        except Exception as error:
            if needed := getattr(error, "needed", ""):
                why = (f"{source}: the app lacks these permissions: {needed}. Add them under OAuth & "
                       "Permissions, reinstall the app and connect again.")
            elif limited := rate_limit(error):
                why = f"{source} is limiting requests, so the token could not be checked: {limited}."
            else:
                why = f"{source} did not accept this token: {describe_error(error)}."
            print(f"{why} Nothing was saved.", file=sys.stderr)
            return 1
    for name, (secret, from_environment) in given.items():
        if from_environment:
            print(f"Using {config.secret_variable(name)} from the environment. It is not saved.")
        else:
            config.save_secret(name, secret.reveal())
            print(f"Saved to {config.secret_path(name)}, readable only by you.")
    config.sources[source] = True
    config.save()
    for note in notes:
        print(note)
    print(f"{source} is connected. Next: indexer sync\nIf `indexer serve` is running, restart it.")
    return 0


def _ask_secret(config: Config, name: str, label: str) -> tuple[Secret, bool]:
    if value := os.environ.get(config.secret_variable(name), "").strip():
        return Secret(value), True
    value = (getpass.getpass(f"{label}: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not value:
        raise ConfigError(f"No token given. Type it when asked, pipe it in, or set "
                          f"{config.secret_variable(name)}.")
    return Secret(value), False


def cmd_disconnect(args: argparse.Namespace) -> int:
    config, source = Config.load(args.home), args.source
    if not args.yes:
        print(f"This deletes everything stored from {source}: text, history, access lists, account links and "
              f"the saved token.\nNothing changes in {source} itself. Type {source} to continue: ",
              end="", flush=True)
        if sys.stdin.readline().strip() != source:
            print("Nothing was deleted.")
            return 1
    with closing(build(config)) as app:
        make_scheduler(app)
        if not forget_jobs(config.db_path, source):
            raise ConfigError(f"{source} is being synced now. Stop `indexer serve` and try again. "
                              "If it crashed, this clears within 2 minutes.")
        was_connected = config.sources.get(source, False)
        config.sources[source] = False
        config.save()
        shrunk = True
        try:
            app.store.forget_source(source)
        except OSError:
            shrunk = False
        finally:
            _delete_tokens(config, source)
    if not shrunk:
        print(f"The {source} data can no longer be searched and its token is deleted, but the text may still "
              f"be inside {config.db_path}, because the file could not be compacted.\nFree some disk space, "
              f"stop `indexer serve`, and run `indexer disconnect {source}` again.", file=sys.stderr)
        return 1
    if not was_connected:
        print(f"{source} was not connected. Checked that nothing from it is stored, and compacted the index.")
        return 0
    print(f"Deleted all {source} data and compacted the index. Backups and copies you made are not touched.\n"
          f"Revoke the token in {source} too.")
    return 0


def _delete_tokens(config: Config, source: str) -> None:
    for name in [source] + (["slack_app"] if source == "slack" else []):
        config.secret_path(name).unlink(missing_ok=True)
        if os.environ.get(config.secret_variable(name)):
            print(f"{config.secret_variable(name)} is still set in the environment.")


def cmd_sync(args: argparse.Namespace) -> int:
    config = Config.load(args.home)
    if not config.enabled_sources():
        raise ConfigError("No source is connected. Run `indexer connect github` first.")
    if args.source and args.source not in config.enabled_sources():
        raise ConfigError(f"{args.source} is not connected. Run `indexer connect {args.source}` first.")
    with closing(build(config)) as app:
        scheduler = make_scheduler(app)
        done = scheduler.run_once(args.source, sweep=args.full)
        for job in scheduler.status():
            if job.last_error:
                print(f"{job.source} {job.kind} did not finish: {job.last_error}")
        unfinished = _unfinished(app, args.source)
    for line in unfinished:
        print(line)
    if not done:
        print("Some work failed or is already running in another process. See `indexer status`.")
    elif unfinished:
        print("Everything else is up to date. Run this again to go on, or leave `indexer serve` running.")
    else:
        print("Up to date.")
    return 0 if done else 1


def _importing(app: App, source: str) -> int | None:
    """How many channels still miss old messages. None if unknown, or if the source has no slow import."""
    if source != "slack":
        return None
    from .connectors.slack import channels_importing
    return channels_importing(app.store.cursor(source))


def _unfinished(app: App, only: str | None = None) -> list[str]:
    return [f"{source}: older messages of {count} channels are still being imported."
            for source in app.config.enabled_sources() if only in (None, source)
            if (count := _importing(app, source))]


def _import_state(app: App) -> list[str]:
    if "slack" in app.config.enabled_sources() and _importing(app, "slack") is None:
        return ["slack: the import of older messages has not started."]
    return _unfinished(app)


def _status(app: App, scheduler: Scheduler) -> dict[str, Any]:
    config, health = app.config, app.store.access_health()

    def when(at: datetime | None) -> str | None:
        return at.isoformat(timespec="seconds") if at else None
    sources: dict[str, Any] = {
        source: {"containers": asdict(health.get(source, NO_CONTAINERS)),
                 "channels_importing": _importing(app, source), "jobs": {}}
        for source in config.enabled_sources()}
    for job in scheduler.status():
        sources.setdefault(job.source, {"jobs": {}})["jobs"][job.kind] = {
            "last_success": when(job.last_success), "last_attempt": when(job.last_attempt),
            "failures": job.failures, "last_error": job.last_error, "next_due": when(job.next_due)}
    return {"home": str(config.home),
            "limits_minutes": {"restricted": config.max_age_restricted_minutes,
                               "members": config.max_age_members_minutes},
            "sources": sources}


def cmd_import_slack(args: argparse.Namespace) -> int:
    from .connectors.slack_export import SlackExport
    config = Config.load(args.home)
    secret = config.secret("slack")
    if not config.sources.get("slack") or secret is None:
        raise ConfigError("Run `indexer connect slack` first, so only channels the app is in are imported.")
    if not args.path.is_file():
        raise ConfigError(f"{args.path} is not a file. Give the .zip file as Slack made it.")
    applied = 0
    with closing(build(config)) as app:
        export = SlackExport(args.path, live=make_connector(config, "slack", secret))
        missing = None
        try:
            for batch in export.batches():
                app.store.apply(batch)
                applied += len(batch.items)
        except Unfinished as error:
            missing = error
    print(f"Imported {applied} messages. Skipped {len(export.skipped_channels)} channels the app is not in.\n"
          "Next: indexer sync slack")
    if missing:
        print(f"Not finished: {missing}")
    return 1 if missing else 0


def cmd_reset_vectors(args: argparse.Namespace) -> int:
    from .dense import ExactDense
    config = Config.load(args.home)
    if not config.semantic_search:
        raise ConfigError("semantic_search is off, so there are no vectors to reset.")
    build(config).close()       # makes sure the tables exist
    with closing(sqlite3.connect(config.db_path, timeout=30, isolation_level=None)) as db:
        ExactDense(embedder=None, path=config.db_path).reset(db)
    print("Vectors dropped. The next sync embeds everything again. Until then search uses keywords only.")
    return 0


def cmd_download_reranker(args: argparse.Namespace) -> int:
    from .models_local import LocalModelUnavailable, download_ettin
    config = Config.load(args.home)
    print("Downloading the reranker from Hugging Face, about 150 MB.")
    try:
        download_ettin(config.reranker_folder)
    except LocalModelUnavailable as error:
        raise ConfigError(f"Nothing changed: {error}.") from None
    print(f"Saved in {config.reranker_folder}." + (
        " Restart the server to use it." if config.rerank
        else f" Set rerank = true in {config.path} and restart the server to use it."))
    return 0


def _reranker_problem(config: Config) -> str | None:
    from .models_local import EttinReranker, LocalModelUnavailable
    model = EttinReranker(config.reranker_folder)
    try:
        model.load()
    except LocalModelUnavailable as error:
        return f"search runs without the reranker: {error}"
    return None if model.device == "GPU" else (
        "the reranker runs on the CPU, which can add most of a minute to each search")


def _warm_reranker(reranker: Any) -> None:
    """Loading takes seconds, so it starts with the server and not with the first search."""
    try:
        reranker.load()
    except Exception as error:
        logging.getLogger(__name__).warning("search runs without the reranker: %s", error)


def cmd_status(args: argparse.Namespace) -> int:
    config = Config.load(args.home)
    with closing(build(config)) as app:
        status = _status(app, make_scheduler(app))
        unfinished = _import_state(app)
    if args.json:
        print(json.dumps(status, indent=2))
        return 0
    limits = status["limits_minutes"]
    print(f"Content is hidden when its access list is older than {limits['restricted']} min "
          f"(private) or {limits['members']} min (open to all members).")
    if not config.enabled_sources():
        print("No source is connected. Run `indexer connect github` first.")
    for source, state in status["sources"].items():
        print(f"\n{source}")
        for kind, job in state["jobs"].items():
            line = f"  {kind:<8} last success {job['last_success'] or 'never'}"
            if job["failures"]:
                line += (f"   {job['failures']} failures, last: {job['last_error']}, "
                         f"next try {job['next_due']}")
            print(line)
        counts = state.get("containers", {})
        if counts.get("incomplete"):
            print(f"  {counts['incomplete']} of {counts['containers']} hidden from everyone: "
                  f"{_cause(source)}. `indexer containers` shows which")
        if counts.get("out_of_date"):
            print(f"  {counts['out_of_date']} of {counts['containers']} hidden from everyone: "
                  f"{OUT_OF_DATE}. `indexer containers` shows which")
    if unfinished:
        print("\n" + "\n".join(unfinished))
    return 0


def _cause(source: str) -> str:
    """Why a reader list is probably incomplete."""
    if source == "github":
        return ("GitHub did not give the full list of collaborators. The token probably lacks write access, "
                "which GitHub asks for to list them")
    return (f"{source.capitalize()} did not give the full list of members. "
            "The app or key may lack access to it")


def cmd_containers(args: argparse.Namespace) -> int:
    """For the administrator only: this list ignores everyone's access."""
    from .store import _excluded  # the rule that is enforced, so that this list cannot disagree with it
    config = Config.load(args.home)
    build(config).close()       # makes sure the table exists
    with closing(sqlite3.connect(config.db_path)) as db:
        rows = db.execute("SELECT id, kind, name, acl_mode, source, acl_complete, observed_at"
                          " FROM containers ORDER BY id").fetchall()
        excluded = _excluded(db, config.admin_rules, {row[0] for row in rows})
        derived = {id for (id,) in db.execute("SELECT container_id FROM container_parents")}
    now = utc_now()
    oldest = {"members": now - config.max_age_members, "restricted": now - config.max_age_restricted}
    causes: set[str] = set()
    for id, kind, name, mode, source, complete, observed_at in rows:
        marks = ""
        if id in config.excluded_containers or source in config.excluded_sources:
            marks = "  EXCLUDED"
        elif id in excluded:
            marks = "  EXCLUDED: " + ("everything it comes from is" if id in derived else "by its earlier id")
        if not complete:
            marks += "  HIDDEN: reader list incomplete"
            causes.add(f"{source}, incomplete: {_cause(source)}.")
        elif observed_at < oldest[mode].timestamp():
            marks += "  HIDDEN: reader list out of date"
            causes.add(f"Out of date: {OUT_OF_DATE}. See `indexer status`.")
        print(f"{id}  {kind}  {name}  {'private' if mode == 'restricted' else 'open to members'}"
              f"{marks}")
    if causes:
        print("\nHidden from everyone until the reader list is good again.")
        print("\n".join(sorted(causes)))
    return 0


def _add_person(store: Any, name: str, email: str) -> str:
    try:
        return store.add_person(name, email)
    except ValueError as refused:
        raise ConfigError(str(refused)) from None


def cmd_people(args: argparse.Namespace) -> int:
    with closing(build(Config.load(args.home))) as app:
        store = app.store
        if args.action == "list":
            for person in store.people():
                accounts = ", ".join(sorted(person.principals)) or "no accounts linked"
                print(f"{person.id}  {person.name}  {accounts}")
        elif args.action == "add":
            print(_add_person(store, args.name, args.email))
        else:
            person_id = _person(store, args.person)
            change = store.link_person if args.action == "link" else store.unlink_person
            try:
                change(person_id, args.account)
            except ValueError:
                raise ConfigError(f"Cannot {args.action} {args.account}. Check the id, and run "
                                  "`indexer sync` first: only accounts seen in a source can be linked."
                                  ) from None
            print(f"{args.action}ed {args.account}")
    return 0


def _person(store: Any, name: str) -> str:
    if found := store.person_for_email(name):
        return found
    if any(person.id == name for person in store.people()):
        return name
    raise ConfigError(f"No single person has the email or id {name}. Use the id from `indexer people list`.")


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

    with closing(build(config)) as app:
        person_id = _person(app.store, args.person)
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
        # Clients start this from any folder and without our environment, so it names the program and the home
        # in full. Forward slashes also work on Windows, where Git Bash would drop backslashes.
        home = ["--home", config.home.resolve().as_posix()]
        command = [Path(sys.executable).as_posix(), "-m", "indexer.cli", *home,
                   "serve", "--stdio", "--agent", agent.id]
        print("\nIn a client on this machine, add an MCP server with this command:\n  "
              + subprocess.list2cmdline(command)
              + "\n\nOr, for a client configured with JSON:\n"
              + json.dumps({"mcpServers": {"company-context": {"command": command[0], "args": command[1:]}}},
                           indent=2))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """For the administrator only: this shows what everyone asked."""
    config = Config.load(args.home)
    person, since = args.person, None
    if person and "@" in person:
        with closing(build(config)) as app:
            person = _person(app.store, person)
    if args.since:
        try:
            since = datetime.fromisoformat(args.since)
        except ValueError:
            raise ConfigError("--since must be a date or time like YYYY-MM-DD, read as UTC.") from None
        since = since.replace(tzinfo=since.tzinfo or UTC)
    limit = args.limit if args.limit is not None or args.json else 100
    records = audit.read(config, person, args.agent, since, limit)
    if args.json:
        print(json.dumps(records, indent=2))
        return 0
    for r in records:
        # As JSON, so that nothing a caller typed can control the terminal.
        print(f"{r['time']}  {r['outcome']:<7}  {r['tool']}  agent={r['agent'] or '-'}  "
              f"person={r['person'] or '-'}  asked={json.dumps(r['asked'])}  "
              f"returned={json.dumps(r['returned'])}")
    if not records:
        print("No records." if config.audit_log else "No records. audit_log is off.")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import token_session
    config = Config.load(args.home)
    if args.web:
        config.web_enabled = True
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
            agent = next((a for a in tokens.list() if a.id == args.agent), None)
            if agent and (state := agent.state(utc_now())) != "active":
                audit.Audit(config).refused("sign_in", agent.id, agent.person_id)
                raise ConfigError(f"Agent {agent.id} is {state}. Run `indexer agent add` to make a new one.")
            audit.Audit(config).refused("sign_in")
            raise ConfigError("No valid agent token. Run `indexer agent add NAME --person EMAIL`, then "
                              "`indexer serve --stdio --agent ID`, or set INDEXER_AGENT_TOKEN.")
    elif only or args.agent:
        raise ConfigError("--only and --agent are for --stdio. Over HTTP the token decides.")

    with closing(build(config)) as app:
        if config.rerank:
            Thread(target=_warm_reranker, args=(app.searcher.reranker,), daemon=True).start()
        if session is not None:
            serve = partial(run_stdio, app.server(session))
        else:
            serve = partial(run_http, app.http(tokens), config.host, config.port)
        scheduler = None if args.no_sync else make_scheduler(app)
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
    # Uvicorn closes a connection after 5 idle seconds, about as long as an agent thinks between two calls.
    # A call sent at that moment fails with a reset, and clients do not repeat it.
    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False, timeout_keep_alive=600)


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
    yield "warn", ("the index is not encrypted: make sure full-disk encryption is on for this drive "
                   "(BitLocker, FileVault or LUKS). This command cannot check that")
    yield ("ok", "index file is intact") if healthy else ("FAIL", "index file is damaged")

    if config.rerank and (problem := _reranker_problem(config)):
        yield "warn", problem

    with closing(build(config)) as app:
        try:
            make_scheduler(app)
        except ConfigError as error:        # such as a token file that others can read
            yield "FAIL", str(error)
            return
        people, health = app.store.people(), app.store.access_health()
        for line in _unfinished(app):
            yield "warn", line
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
            counts = health.get(source, NO_CONTAINERS)
            if not counts.containers:
                yield "FAIL", f"{source}: nothing synced yet. Run `indexer sync`"
            elif not counts.incomplete and not counts.out_of_date:
                yield "ok", f"{source}: access lists are fresh"
            if counts.incomplete:
                yield ("FAIL" if counts.incomplete == counts.containers else "warn",
                       f"{source}: {counts.incomplete} of {counts.containers} hidden from everyone: "
                       f"{_cause(source)}. `indexer containers` shows which")
            if counts.out_of_date:
                yield ("FAIL" if counts.out_of_date == counts.containers else "warn",
                       f"{source}: {counts.out_of_date} of {counts.containers} hidden from everyone: "
                       f"{OUT_OF_DATE}. Run `indexer sync`, or see `indexer status`")
            if not any(p.startswith(f"{source}:") for person in people for p in person.principals):
                yield "warn", f"{source}: no person has an account here, so nobody can read it"
    if not any(a.state(datetime.now(UTC)) == "active"
               for a in AgentTokens(config.db_path, config.server_id).list()):
        yield "warn", "no active agent: run `indexer agent add NAME --person EMAIL`"


# Arguments

def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import main  # loading MCP takes seconds
    calls = logging.getLogger("indexer")
    level = calls.level
    calls.setLevel(logging.WARNING)     # the log line of each call is noise here
    try:
        main()
    finally:
        calls.setLevel(level)
    return 0


def cmd_estimate(args: argparse.Namespace) -> int:
    if args.people < 1:
        raise ConfigError("--people must be at least 1")
    names = [args.profile] if args.profile else profile_names()
    print("\n\n".join(describe(estimate(name, args.people, args.runs)) for name in names))
    return 0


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

    export = add("import-slack", cmd_import_slack, "Load a Slack export, to avoid a slow first import")
    export.add_argument("path", type=Path)

    disconnect = add("disconnect", cmd_disconnect, "Delete everything stored from a source")
    disconnect.add_argument("source", choices=SOURCES)
    disconnect.add_argument("--yes", action="store_true", help="do not ask first")

    sync = add("sync", cmd_sync, "Sync now")
    sync.add_argument("source", nargs="?", choices=SOURCES)
    sync.add_argument("--full", action="store_true", help="also look for deletions that were missed")

    add("reset-vectors", cmd_reset_vectors, "Embed everything again, after the embedding model changed")

    add("download-reranker", cmd_download_reranker, "Fetch the optional local model that orders results "
        "better, for the rerank setting")

    status = add("status", cmd_status, "Show each source's last sync and whether its content is hidden")
    status.add_argument("--json", action="store_true")

    add("containers", cmd_containers, "List every channel, team and repository with its id")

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
    serve.add_argument("--web", action="store_true", help="also serve the browser search page")

    record = add("audit", cmd_audit, "Show who searched and read what. For the administrator")
    record.add_argument("--person", help="email or person id")
    record.add_argument("--agent", help="agent id")
    record.add_argument("--since", metavar="YYYY-MM-DD", help="from this date or time, UTC")
    record.add_argument("--limit", type=int, help="the newest N records (default: 100, or all with --json)")
    record.add_argument("--json", action="store_true", help="export as JSON")

    add("demo", cmd_demo, "Show two people getting different answers, with invented data and no accounts")

    cost = add("estimate", cmd_estimate, "Estimate what each profile costs, with its measured quality if any")
    cost.add_argument("profile", nargs="?", choices=profile_names(), help="default: all of them")
    cost.add_argument("--people", type=int, default=200, help="company size")
    cost.add_argument("--runs", type=Path, default=RUNS, help="folder with recorded benchmark runs")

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
    except sqlite3.Error as error:
        if problem := database_problem(error):
            busy = "is busy" in problem
            print(f"{problem[0].upper()}{problem[1:]}. " + (
                "Wait a minute and run this again, or stop `indexer serve` first." if busy
                else f"The file is {args.home / 'index.db'}."), file=sys.stderr)
        else:
            print(f"Unexpected database error: {describe_error(error)}.", file=sys.stderr)
    except Exception as error:
        # Messages can hold tokens, URLs and private names.
        print(f"Unexpected error: {describe_error(error)}. `indexer doctor` checks the setup.",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
