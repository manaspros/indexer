import http.client
import io
import json
import socket
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fixtures.slack.fake import FakeSlack
from server_fakes import FakeSearcher, FakeStore, item

from indexer import cli, config, models_local
from indexer.app import App
from indexer.auth import AgentTokens
from indexer.config import Config
from indexer.connectors import slack, slack_export
from indexer.models import AccessHealth, Acl, Container, Person, SyncBatch
from indexer.ports import Unfinished
from indexer.profiles import profile_names
from indexer.store import SqliteStore

SECRET = "ghp_verysecret"


class AdminStore(FakeStore):
    """Adds the administrator's side and accepts batches."""

    def __init__(self):
        super().__init__({"slack:channel:payments": ["p1"]}, [item("slack:msg:1", "slack:channel:payments")])
        self.persons = {}
        self.batches = []

    def add_person(self, name, email):
        person = f"p{len(self.persons) + 1}"
        self.persons[person] = [name, email, set()]
        return person

    def link_person(self, person_id, principal_id):
        if principal_id == "github:user:404":
            raise ValueError("not a known user account")
        self.persons[person_id][2].add(principal_id)

    def unlink_person(self, person_id, principal_id):
        self.persons[person_id][2].discard(principal_id)

    def people(self):
        return [Person(i, p[0], frozenset(p[2])) for i, p in self.persons.items()]

    def person_for_email(self, email):
        return next((i for i, p in self.persons.items() if p[1] == email), None)

    def incarnation(self, container_id):
        return 1

    def reply_threads(self, container_id):
        return set()

    def apply(self, batch):
        self.batches.append(batch)

    def record_sync(self, source, at):
        pass

    health = {"github": AccessHealth(1, 0, 0)}

    def access_health(self):
        return self.health

    def forget_source(self, source):
        self.forgotten = source

    def close(self):
        pass


class Connector:
    def __init__(self, source, fail=False):
        self.source, self.fail = source, fail

    def access(self, sweep=True):
        if self.fail:
            raise RuntimeError(f"401 for {SECRET}")
        yield SyncBatch(self.source, datetime.now(UTC))

    def sync(self, cursor, incarnation, reply_threads):
        yield SyncBatch(self.source, datetime.now(UTC), cursor="c")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """One home folder, a fake store and fake connectors. Returns a function that runs a command."""
    store, broken = AdminStore(), set()
    monkeypatch.setenv("INDEXER_HOME", str(tmp_path / "home"))
    for source in config.SOURCES:
        monkeypatch.delenv(Config.secret_variable(source), raising=False)
    monkeypatch.setattr(config, "restrict", lambda path: None)
    monkeypatch.setattr(config, "readable_by_others", lambda path: False)
    monkeypatch.setattr(cli, "readable_by_others", lambda path: False)     # nothing restricts the folder here
    monkeypatch.setattr(cli, "build", lambda c: App(c, store, FakeSearcher(store), None, None))
    monkeypatch.setattr(cli, "make_connector", lambda c, source, secret: Connector(source, source in broken))

    class World:
        home = tmp_path / "home"

        def __call__(self, *argv, stdin=""):
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
            return cli.main(list(argv))
    world = World()
    world.store, world.broken = store, broken
    return world


@pytest.fixture
def ready(world):
    assert world("init", "--name", "Asha", "--email", "asha@example.com") == 0
    return world


def test_commands_before_init_say_what_to_run(world, capsys):
    assert world("status") == 1
    assert "indexer init" in capsys.readouterr().err


def test_init_creates_settings_and_the_first_person_once(ready):
    before = Config.load(ready.home)
    assert ready("init", "--name", "Asha", "--email", "asha@example.com") == 0
    assert Config.load(ready.home) == before
    assert len(ready.store.persons) == 1


def test_connect_reads_the_token_from_stdin_checks_it_and_never_prints_it(ready, capsys):
    assert ready("connect", "github", "--include", "acme/api", stdin=SECRET + "\n") == 0
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    saved = Config.load(ready.home)
    assert saved.enabled_sources() == ["github"]
    assert saved.github_include == {"acme/api"}
    assert saved.secret("github").reveal() == SECRET


def test_connect_uses_the_environment_without_saving_it(ready, monkeypatch):
    monkeypatch.setenv("INDEXER_LINEAR_TOKEN", SECRET)
    assert ready("connect", "linear") == 0
    assert not Config.load(ready.home).secret_path("linear").exists()


def test_a_token_that_fails_its_check_is_neither_saved_nor_enabled(ready, capsys):
    ready.broken.add("github")
    assert ready("connect", "github", stdin=SECRET) == 1
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err and "RuntimeError" in out.err
    assert Config.load(ready.home).enabled_sources() == []
    assert not Config.load(ready.home).secret_path("github").exists()


def test_a_token_on_the_command_line_is_not_accepted(ready):
    with pytest.raises(SystemExit):
        ready("connect", "github", "--token", SECRET)


def test_sync_runs_now_and_its_exit_code_tells_the_truth(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    assert ready("sync") == 0
    assert [b.cursor for b in ready.store.batches] == [None, "c"]
    ready.broken.add("github")
    assert ready("sync", "github") == 1
    assert SECRET not in capsys.readouterr().out


def test_sync_without_sources_says_so(ready, capsys):
    assert ready("sync") == 1
    assert "indexer connect" in capsys.readouterr().err


def test_status_publishes_limits_and_what_is_hidden(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    capsys.readouterr()
    assert ready("status", "--json") == 0
    status = json.loads(capsys.readouterr().out)
    assert status["limits_minutes"] == {"restricted": 60, "members": 1440}
    assert status["sources"]["github"]["jobs"]["access"]["last_success"] is None
    ready("sync")
    capsys.readouterr()
    ready("status", "--json")
    status = json.loads(capsys.readouterr().out)
    assert status["sources"]["github"]["jobs"]["access"]["last_success"] is not None
    assert ready("status") == 0
    assert "github" in capsys.readouterr().out


def test_people_can_be_linked_and_unlinked_by_email(ready, capsys):
    assert ready("people", "link", "asha@example.com", "github:user:7") == 0
    assert ready.store.people()[0].principals == {"github:user:7"}
    ready("people", "list")
    assert "github:user:7" in capsys.readouterr().out
    assert ready("people", "unlink", "asha@example.com", "github:user:7") == 0
    assert ready.store.people()[0].principals == frozenset()
    assert ready("people", "link", "nobody@example.com", "github:user:7") == 1


def test_agent_token_goes_to_a_private_file_and_is_not_printed(ready, capsys):
    assert ready("agent", "add", "Claude Code", "--person", "asha@example.com") == 0
    out = capsys.readouterr()
    tokens = AgentTokens(ready.home / "index.db", Config.load(ready.home).server_id)
    agent = tokens.list()[0]
    saved = Config.load(ready.home).secret(agent.id).reveal()
    assert tokens.verify(saved).person_id == "p1"
    assert saved not in out.out + out.err
    assert agent.id in out.out
    assert agent.grant.private is False


def test_agent_token_is_shown_only_on_request_and_then_not_kept(ready, capsys):
    ready("agent", "add", "Remote", "--person", "asha@example.com", "--show", "--source", "github",
          "--container", "github:repo:1", "--days", "7")
    out = capsys.readouterr().out
    token = next(word for word in out.split() if word.startswith("idx_"))
    config_ = Config.load(ready.home)
    agent = AgentTokens(ready.home / "index.db", config_.server_id).verify(token)
    assert agent.grant.sources == {"github"} and agent.grant.containers == {"github:repo:1"}
    assert (agent.expires_at - agent.created_at).days == 7
    assert config_.secret(agent.id) is None


def test_agent_list_and_revoke(ready, capsys):
    ready("agent", "add", "Claude Code", "--person", "asha@example.com")
    config_ = Config.load(ready.home)
    agent = AgentTokens(ready.home / "index.db", config_.server_id).list()[0]
    capsys.readouterr()
    ready("agent", "list")
    assert "active" in capsys.readouterr().out
    assert ready("agent", "revoke", agent.id) == 0
    assert not config_.secret_path(agent.id).exists()
    assert ready("agent", "revoke", agent.id) == 1
    ready("agent", "list")
    assert "revoked" in capsys.readouterr().out


def test_agents_need_a_known_person_and_a_real_source(ready):
    assert ready("agent", "add", "x", "--person", "nobody@example.com") == 1
    with pytest.raises(SystemExit):
        ready("agent", "add", "x", "--person", "asha@example.com", "--source", "hr")


def test_serve_local_uses_the_agents_saved_token(ready, monkeypatch):
    ready("agent", "add", "Claude Code", "--person", "asha@example.com")
    agent = AgentTokens(ready.home / "index.db", Config.load(ready.home).server_id).list()[0]
    served = {}
    monkeypatch.setattr(cli, "run_stdio", lambda server: served.update(server=server))
    monkeypatch.setattr(App, "server", lambda self, session: served.update(session=session()))
    assert ready("serve", "--stdio", "--agent", agent.id, "--only", "slack", "--no-sync") == 0
    assert served["session"].agent_id == agent.id
    assert served["session"].caller.session_sources == {"slack"}


def test_serve_local_without_a_valid_token_refuses_to_start(ready, capsys):
    assert ready("serve", "--stdio", "--agent", "agent_none", "--no-sync") == 1
    assert "agent add" in capsys.readouterr().err


def test_an_agent_id_cannot_point_at_another_secret(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    for name in ("github", "../config.toml"):
        assert ready("serve", "--stdio", "--agent", name, "--no-sync") == 1


def test_serve_http_binds_to_this_machine(ready, monkeypatch):
    bound = {}
    monkeypatch.setattr(cli, "run_http", lambda app, host, port: bound.update(host=host, port=port))
    assert ready("serve", "--no-sync") == 0
    assert bound == {"host": "127.0.0.1", "port": 8765}


def test_doctor_lists_problems_and_fails_on_serious_ones(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    good, ready.store.health = ready.store.health, {}
    capsys.readouterr()
    assert ready("doctor") == 1
    out = capsys.readouterr().out
    assert "nothing synced yet" in out and SECRET not in out
    ready("sync")
    ready.store.health = good
    ready("people", "link", "asha@example.com", "github:user:7")
    ready("agent", "add", "Claude Code", "--person", "asha@example.com")
    capsys.readouterr()
    assert ready("doctor") == 0
    Config.load(ready.home).secret_path("github").unlink()
    assert ready("doctor") == 1


def test_unexpected_errors_do_not_print_their_message(ready, monkeypatch, capsys):
    def explode(c):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(cli, "build", explode)
    assert ready("status") == 1
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err and "RuntimeError" in out.err


def test_disconnect_deletes_the_data_the_token_and_the_schedule(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    ready("sync")
    assert ready("disconnect", "github", stdin="no\n") == 1
    assert not hasattr(ready.store, "forgotten")
    assert ready("disconnect", "github", stdin="github\n") == 0
    assert ready.store.forgotten == "github"
    config_ = Config.load(ready.home)
    assert config_.enabled_sources() == [] and config_.secret("github") is None
    capsys.readouterr()
    ready("status")
    assert "No source is connected" in capsys.readouterr().out


def test_doctor_asks_for_disk_encryption(ready, capsys):
    ready("doctor")
    assert "full-disk encryption" in capsys.readouterr().out


def test_disconnect_removes_the_token_even_if_the_file_cannot_shrink(ready, capsys):
    ready("connect", "github", stdin=SECRET)

    def full_disk(source):
        raise OSError("no space")
    forget, ready.store.forget_source = ready.store.forget_source, full_disk
    capsys.readouterr()
    assert ready("disconnect", "github", "--yes") == 1
    assert "again" in capsys.readouterr().err
    config_ = Config.load(ready.home)
    assert config_.secret("github") is None and config_.enabled_sources() == []
    ready.store.forget_source = forget
    assert ready("disconnect", "github", "--yes") == 0
    assert ready.store.forgotten == "github"


def test_linking_an_unknown_account_says_to_sync_first(ready, capsys):
    assert ready("people", "link", "asha@example.com", "github:user:404") == 1
    assert "indexer sync" in capsys.readouterr().err


def test_doctor_reports_a_loose_app_token_file(ready, monkeypatch, capsys):
    ready("connect", "slack", stdin=SECRET)
    Config.load(ready.home).save_secret("slack_app", "xapp-1")
    monkeypatch.setattr(config, "readable_by_others", lambda path: path.name == "slack_app")
    capsys.readouterr()
    assert ready("doctor") == 1
    assert "other users" in capsys.readouterr().out


def test_the_printed_client_setup_names_a_home_set_by_the_environment(ready, monkeypatch, capsys):
    monkeypatch.setenv("INDEXER_HOME", str(ready.home))
    capsys.readouterr()
    ready("agent", "add", "x", "--person", "asha@example.com")
    printed = capsys.readouterr().out
    server = json.loads(printed[printed.index("{"):])["mcpServers"]["company-context"]
    assert server["args"][2:4] == ["--home", ready.home.resolve().as_posix()]
    assert "\\" not in printed          # Git Bash would drop them


def test_a_revoked_agent_is_told_so(ready, capsys):
    ready("agent", "add", "x", "--person", "asha@example.com")
    agent_id = AgentTokens(ready.home / "index.db", Config.load(ready.home).server_id).list()[-1].id
    ready("agent", "revoke", agent_id)
    capsys.readouterr()
    assert ready("serve", "--stdio", "--agent", agent_id) == 1
    assert "is revoked" in capsys.readouterr().err


def test_disconnecting_again_says_it_was_not_connected(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    ready("disconnect", "github", "--yes")
    capsys.readouterr()
    assert ready("disconnect", "github", "--yes") == 0
    assert "was not connected" in capsys.readouterr().out


def test_a_busy_index_is_explained(ready, monkeypatch, capsys):
    home = ready.home / "index.db"
    with closing(sqlite3.connect(home, isolation_level=None)) as holder, \
            closing(sqlite3.connect(home, timeout=0)) as other:
        holder.execute("BEGIN IMMEDIATE")

        def blocked(config):
            other.execute("CREATE TABLE x (y)")
        monkeypatch.setattr(cli, "build", blocked)
        assert ready("status") == 1
    err = capsys.readouterr().err
    assert "index is busy" in err and "OperationalError" not in err


def test_containers_hidden_for_want_of_readers_are_counted(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    ready("sync")
    ready.store.health = {"github": AccessHealth(5, 2, 1)}
    capsys.readouterr()
    ready("status", "--json")
    counts = json.loads(capsys.readouterr().out)["sources"]["github"]["containers"]
    assert counts == {"containers": 5, "incomplete": 2, "out_of_date": 1}
    for command in ("status", "doctor"):
        ready(command)
        out = capsys.readouterr().out
        assert "2 of 5 hidden from everyone" in out and "write access" in out
        assert "1 of 5 hidden from everyone" in out


def test_containers_names_the_hidden_ones_and_why(ready, capsys, monkeypatch):
    now = datetime.now(UTC)

    def repo(n, acl):
        return Container(f"github:repo:{n}", "github", "repo", f"acme/{n}", acl)
    with closing(SqliteStore(ready.home / "index.db")) as store:
        store.apply(SyncBatch("github", now, containers=[
            repo(1, Acl("restricted", frozenset(), now)),
            repo(2, Acl("restricted", frozenset(), now, complete=False)),
            repo(3, Acl("restricted", frozenset(), now - timedelta(minutes=61))),
            repo(4, Acl("members", frozenset(), now - timedelta(minutes=61)))]))
    capsys.readouterr()
    assert ready("containers") == 0
    out = capsys.readouterr().out
    lines = {line.split("  ")[0]: line for line in out.splitlines() if line.startswith("github:repo")}
    assert "incomplete" in lines["github:repo:2"] and "out of date" in lines["github:repo:3"]
    assert "HIDDEN" not in lines["github:repo:1"] + lines["github:repo:4"]
    assert "write access" in out


def test_an_unfinished_slack_import_is_not_up_to_date(ready, capsys, monkeypatch):
    ready("connect", "slack", stdin=SECRET)
    left = [3]
    monkeypatch.setattr(slack, "channels_importing", lambda cursor: left[0])
    capsys.readouterr()
    assert ready("sync") == 0
    out = capsys.readouterr().out
    assert "3 channels are still being imported" in out and "Up to date." not in out
    ready("status")
    assert "3 channels are still being imported" in capsys.readouterr().out
    left[0] = None
    ready("status")
    assert "import of older messages has not started" in capsys.readouterr().out
    left[0] = 0
    ready("sync")
    assert "Up to date." in capsys.readouterr().out


def test_estimate_gives_costs_and_says_what_was_never_measured(tmp_path, capsys):
    assert cli.main(["estimate", "--runs", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    for name in profile_names():
        assert f"Profile {name}, 200 people" in out
    assert out.count("Answer quality: not measured") == len(profile_names())


def test_estimate_shows_quality_only_from_a_recorded_run(tmp_path, capsys):
    arm = {"config": {"mode": "agent", "embedder": None, "reranker": None, "extra_tools": False,
                      "terms": "none"},
           "quality": {"score": {"mean": 0.42, "low": 0.35, "high": 0.49, "questions": 150}},
           "missing": 0, "leaks": {"cases_with_leaks": 0}}
    (tmp_path / "r.json").write_text(json.dumps({
        "format": 1, "id": "r", "dataset": "d", "split": "dev", "model": "m", "arms": {"agent": arm}}))
    assert cli.main(["estimate", "lexical-only", "--people", "50", "--runs", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "50 people" in out and "42.0 of 100" in out and "not measured" not in out


def test_estimate_refuses_bad_input_plainly(tmp_path, capsys):
    assert cli.main(["estimate", "--people", "0", "--runs", str(tmp_path)]) == 1
    assert "at least 1" in capsys.readouterr().err


def test_an_out_of_date_source_is_a_failure_for_doctor(ready, capsys):
    ready("connect", "github", stdin=SECRET)
    ready.store.health = {"github": AccessHealth(4, 0, 4)}
    capsys.readouterr()
    ready("doctor")
    assert "FAIL  github: 4 of 4 hidden from everyone" in capsys.readouterr().out


def test_a_slack_export_says_what_it_could_not_finish(ready, tmp_path, capsys, monkeypatch):
    class Export:
        skipped_channels = ["C8"]

        def __init__(self, path, live):
            pass

        def batches(self):
            yield SyncBatch("slack", datetime.now(UTC), items=[item("slack:msg:7", "slack:channel:payments")])
            raise Unfinished("slack: everything else was done, but not C9 (fatal_error)")
    monkeypatch.setattr(slack_export, "SlackExport", Export)
    ready("connect", "slack", stdin=SECRET)
    (tmp_path / "x.zip").write_bytes(b"")
    capsys.readouterr()
    assert ready("import-slack", str(tmp_path / "x.zip")) == 1
    out, err = capsys.readouterr()
    assert "Imported 1 messages" in out and "but not C9 (fatal_error)" in out and "Unexpected" not in err


def test_containers_marks_everything_an_exclusion_covers_and_says_why(ready, capsys):
    now = datetime.now(UTC)

    def team(name, **lineage):
        return Container(f"linear:team:{name}", "linear", "team", name, Acl("restricted", frozenset(), now),
                         **lineage)
    with closing(SqliteStore(ready.home / "index.db")) as store:
        store.apply(SyncBatch("linear", now, containers=[
            team("hr"), team("open"), team("moved", formerly="linear:team:old"),
            team("part", parents=frozenset({"linear:team:hr"})),
            team("mixed", parents=frozenset({"linear:team:hr", "linear:team:open"}))]))
    settings = Config.load(ready.home)
    settings.excluded_containers = ["linear:team:hr", "linear:team:old"]
    settings.save()
    capsys.readouterr()
    assert ready("containers") == 0
    lines = {line.split("  ")[0]: line for line in capsys.readouterr().out.splitlines()}
    assert lines["linear:team:hr"].endswith("EXCLUDED")
    assert "EXCLUDED: by its earlier id" in lines["linear:team:moved"]
    assert "EXCLUDED: everything it comes from is" in lines["linear:team:part"]
    assert "EXCLUDED" not in lines["linear:team:open"] + lines["linear:team:mixed"]


def test_the_reranker_is_downloaded_only_by_its_command(ready, monkeypatch, capsys, tmp_path):
    folders = []
    monkeypatch.setattr(models_local, "download_ettin", folders.append)
    assert ready("download-reranker") == 0
    assert folders and folders[0].parts[-2:] == ("models", "ettin")
    assert "rerank = true" in capsys.readouterr().out

    def fail(folder):
        raise models_local.LocalModelUnavailable("could not download tokenizer.json: ConnectError")
    monkeypatch.setattr(models_local, "download_ettin", fail)
    assert ready("download-reranker") == 1
    assert "ConnectError" in capsys.readouterr().err


def test_doctor_says_why_the_reranker_is_not_used(ready, monkeypatch, capsys):
    assert "reranker" not in (ready("doctor"), capsys.readouterr().out)[1]
    load = Config.load
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, home: replace(load(home), rerank=True)))
    ready("doctor")
    assert "search runs without the reranker" in capsys.readouterr().out


def test_doctor_warns_when_the_reranker_would_run_on_the_cpu(ready, monkeypatch, capsys):
    monkeypatch.setattr(models_local.EttinReranker, "load", lambda self: setattr(self, "device", "CPU"))
    load = Config.load
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, home: replace(load(home), rerank=True)))
    ready("doctor")
    assert "runs on the CPU" in capsys.readouterr().out


def test_a_connection_survives_the_pause_between_two_calls():
    """With uvicorn's default of 5 seconds, a call after the pause below fails."""
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body"})

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    threading.Thread(target=cli.run_http, args=(app, "127.0.0.1", port), daemon=True).start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port)).close()
            break
        except OSError:
            time.sleep(0.1)
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    client.connect()
    client.auto_open = 0        # do not hide a closed connection by opening another
    for pause in (6, 0):
        client.request("GET", "/")
        assert client.getresponse().read() == b""
        time.sleep(pause)


def test_connecting_slack_names_the_permission_the_app_lacks(ready, capsys, monkeypatch):
    fake = FakeSlack()
    fake.channel("CPRIV", "leads", ["UBOT"], private=True)
    fake.fail["conversations.history"] = {"error": "missing_scope", "needed": "groups:history"}
    monkeypatch.setattr(cli, "make_connector", lambda config, source, secret: fake.connector())
    assert ready("connect", "slack", stdin=SECRET) == 1
    printed = capsys.readouterr()
    assert "groups:history" in printed.err and "Nothing was saved" in printed.err
    assert SECRET not in printed.out + printed.err
    fake.fail.clear()
    fake.members["CPRIV"] = []
    assert ready("connect", "slack", stdin=SECRET) == 0
    assert "not checked" in capsys.readouterr().out


@pytest.mark.parametrize("method", ["users.list", "conversations.history"])
@pytest.mark.parametrize("wait", [30, 14400])
def test_connecting_while_slack_limits_us_does_not_blame_the_token(ready, capsys, monkeypatch, method, wait):
    fake = FakeSlack()
    fake.channel("CPRIV", "leads", ["UBOT"], private=True)
    fake.limit_always, fake.retry_after = {method}, wait
    monkeypatch.setattr(cli, "make_connector", lambda config, source, secret: fake.connector())
    assert ready("connect", "slack", stdin=SECRET) == 1
    printed = capsys.readouterr()
    assert "limiting requests" in printed.err and "UTC" in printed.err
    assert "did not accept" not in printed.err and SECRET not in printed.out + printed.err


def test_a_refused_person_says_why(ready, monkeypatch, capsys):
    def refuse(name, email):
        raise ValueError(f"{email} was on a deactivated or shared account")

    monkeypatch.setattr(ready.store, "add_person", refuse)
    assert ready("people", "add", "Sam", "sam@example.com") == 1
    assert "deactivated or shared" in capsys.readouterr().err
    assert ready("init", "--email", "sam@example.com") == 1
    assert "deactivated or shared" in capsys.readouterr().err
