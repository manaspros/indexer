"""A fake source through the real scheduler, store, indexes, tools and MCP server."""
import json
import re
import sqlite3
import zipfile
from contextlib import closing
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from fixtures.slack import fake
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from indexer import cli
from indexer.app import build
from indexer.auth import AgentTokens
from indexer.config import Config
from indexer.models import Acl, AdminRules, Change, Container, Grant, Item, Link, Principal, SyncBatch
from indexer.server import token_session
from indexer.sync import Scheduler

PAYMENTS, LEADS = "slack:channel:C1", "slack:channel:C2"
ASHA, BEN = "slack:user:U1", "slack:user:U2"


class FakeSlack:
    """Behaves like a source: it can lose a member, a message or its connection."""
    source = "slack"

    def __init__(self):
        self.now = lambda: datetime.now(UTC)
        self.members = {PAYMENTS: ("members", set()), LEADS: ("restricted", {ASHA})}
        self.messages = {
            "slack:msg:C1/1": (PAYMENTS, "Retry storm in the payment service, see <#C2>"),
            "slack:msg:C1/2": (PAYMENTS, "Rolled back the retry change"),
            "slack:msg:C2/1": (LEADS, "Retry budget is confidential: codename Zebra"),
        }
        self.down = False

    def _containers(self):
        return [Container(c, "slack", "channel", {PAYMENTS: "payments", LEADS: "leads"}[c],
                          Acl(mode, frozenset(people), self.now()))
                for c, (mode, people) in self.members.items()]

    def access(self, sweep=True):
        if self.down:
            raise ConnectionError
        people = [Principal(ASHA, "slack", "user", "Asha", "asha@example.com", True),
                  Principal(BEN, "slack", "user", "Ben", "ben@example.com", True)]
        yield SyncBatch("slack", self.now(), containers=self._containers(), principals=people,
                        all_containers=frozenset(self.members))

    def sync(self, cursor, incarnation, reply_threads):
        at = self.now() - timedelta(days=1)
        yield SyncBatch(
            "slack", self.now(), cursor="1", containers=self._containers(),
            items=[Item(id, "slack", container, "message", body[:30], body, at, at, ASHA,
                        f"https://slack.example/{id}", thread_id="slack:msg:C1/1" if "C1" in id else None,
                        properties={"key": id[-4:]})
                   for id, (container, body) in self.messages.items()],
            changes=[Change("slack:msg:C1/1", "status", None, "open", at, BEN)])


class Company:
    def __init__(self, home, **config):
        self.slack = FakeSlack()
        self.config = Config(home, server_id="server-a", extra_tools=True, **config)
        self.app = build(self.config)
        self.asha = self.app.store.add_person("Asha", "asha@example.com")
        self.ben = self.app.store.add_person("Ben", "ben@example.com")
        self.tokens = AgentTokens(self.config.db_path, "server-a")
        self.scheduler = Scheduler(self.config.db_path, self.app.store, {"slack": lambda: self.slack})
        assert self.scheduler.run_once() is True

    def ask(self, person, tool, arguments, grant=Grant()):
        _, token = self.tokens.issue(person, "agent", grant)
        server = self.app.server(token_session(self.tokens, lambda: token))

        async def main():
            async with Client(server) as client:
                return await client.call_tool(tool, arguments)
        return anyio.run(main)

    def search(self, person, query, grant=Grant(), **arguments):
        result = self.ask(person, "search_context", {"queries": [query], **arguments}, grant)
        assert not result.is_error, result.content
        return result.structured_content

    def found(self, *args, **kwargs):
        return {r["ref"] for r in self.search(*args, **kwargs)["results"]}


@pytest.fixture
def company(tmp_path):
    made = Company(tmp_path)
    yield made
    made.app.close()


ALL = Grant(private=True)
PUBLIC = {"slack:msg:C1/1", "slack:msg:C1/2"}


def test_each_caller_finds_exactly_what_they_can_open(company):
    assert company.found(company.asha, "retry", ALL) == PUBLIC | {"slack:msg:C2/1"}
    assert company.found(company.asha, "retry") == PUBLIC
    assert company.found(company.ben, "retry", ALL) == PUBLIC
    assert company.found("person:unknown", "retry", ALL) == set()


def test_hidden_message_changes_nothing_for_others(company, tmp_path):
    before = company.search(company.ben, "retry zebra", ALL)
    (tmp_path / "twin").mkdir()
    twin = Company(tmp_path / "twin")
    del twin.slack.messages["slack:msg:C2/1"], twin.slack.members[LEADS]
    twin.scheduler.run_once()
    after = twin.search(twin.ben, "retry zebra", ALL)
    twin.app.close()
    for answer in (before, after):
        answer.pop("result_id"), answer.pop("coverage")
        for result in answer["results"]:
            result.pop("created")
    assert before == after
    assert "Zebra" not in str(before) and "leads" not in str(before) and "C2" not in str(before)


def test_channel_names_show_only_to_people_in_the_channel(company):
    def text(person):
        return company.ask(person, "read_source", {"ref": "slack:msg:C1/1"}, ALL
                           ).structured_content["parts"][0]["text"]
    assert "leads" in text(company.asha)
    assert "leads" not in text(company.ben) and "C2" not in text(company.ben)


def test_searching_for_a_hidden_channel_id_is_like_searching_for_a_made_up_one(company):
    def answer(term):
        page = company.ask(company.ben, "search_context", {"queries": [], "exact": [term]}, ALL
                           ).structured_content
        return [r["ref"] for r in page["results"]], page.get("next_offset"), page["message"]
    assert answer("C2") == answer("C9")


def test_forbidden_and_unknown_look_the_same_in_every_tool(company):
    for tool, name in (("read_source", "ref"), ("get_entity", "entity"), ("get_history", "entity")):
        hidden = company.ask(company.ben, tool, {name: "slack:msg:C2/1"}, ALL)
        unknown = company.ask(company.ben, tool, {name: "slack:msg:C9/9"}, ALL)
        assert hidden.is_error and hidden.content == unknown.content
        assert not company.ask(company.asha, tool, {name: "slack:msg:C2/1"}, ALL).is_error


def test_thread_and_history_read_through_the_same_rules(company):
    page = company.ask(company.ben, "read_source", {"ref": "slack:msg:C1/2", "thread": True})
    assert {p["ref"] for p in page.structured_content["parts"]} == PUBLIC
    answer = company.ask(company.ben, "get_history", {"entity": "slack:msg:C1/1"})
    events = answer.structured_content["events"]
    assert "open" in [e["new"] for e in events]


def test_removed_member_loses_access_at_the_next_access_sync(company):
    company.slack.members[LEADS] = ("restricted", set())
    assert "slack:msg:C2/1" in company.found(company.asha, "zebra", ALL)
    company.scheduler._claim = lambda source, kind, force, real=company.scheduler._claim: (
        kind == "access" and real(source, kind, force))
    company.scheduler.run_once()
    assert company.found(company.asha, "zebra", ALL) == set()


def test_failing_access_sync_hides_content_once_each_limit_passes(company):
    company.slack.down = True
    real = company.app.store._clock
    assert company.scheduler.run_once() is False
    for hours, visible in ((0.9, PUBLIC | {"slack:msg:C2/1"}), (1.1, PUBLIC), (23.9, PUBLIC), (24.1, set())):
        company.app.store._clock = lambda h=hours: real() + timedelta(hours=h)
        assert company.found(company.asha, "retry", ALL) == visible, hours
    assert company.search(company.asha, "retry", ALL)["coverage"] == {}


def test_administrator_exclusions_apply_to_everyone(tmp_path):
    company = Company(tmp_path, excluded_containers=frozenset({LEADS}))
    assert company.config.admin_rules == AdminRules(excluded_containers=frozenset({LEADS}))
    assert company.found(company.asha, "retry", ALL) == PUBLIC
    company.app.close()


def test_agent_grant_by_source_and_by_named_container(company):
    assert company.found(company.asha, "retry", Grant(sources=frozenset({"github"}))) == set()
    assert "slack:msg:C2/1" in company.found(company.asha, "zebra", Grant(containers=frozenset({LEADS})))
    assert company.found(company.ben, "zebra", Grant(containers=frozenset({LEADS}))) == set()


def test_the_printed_command_works_as_a_real_local_process(tmp_path, capsys):
    """What an MCP client does: start `indexer serve --stdio` and talk to it over its pipes."""
    company = Company(tmp_path)
    company.app.close()
    company.config.save()
    assert cli.main(["--home", str(tmp_path), "agent", "add", "x", "--person", "asha@example.com"]) == 0
    agent_id = company.tokens.list()[-1].id
    printed = capsys.readouterr().out
    assert agent_id in printed
    client_settings = json.loads(printed[printed.index("{"):])
    server = StdioServerParameters(**client_settings["mcpServers"]["company-context"])

    async def main():
        async with Client(stdio_client(server)) as client:
            return await client.call_tool("search_context", {"queries": ["retry"]})
    result = anyio.run(main)
    assert {r["ref"] for r in result.structured_content["results"]} == PUBLIC


class WordEmbedder:
    name, dim = "words", 8

    def documents(self, texts):
        return [self.query(text) for text in texts]

    def query(self, text):
        return [1.0 + sum(word.count(c) for word in text.lower().split()) for c in "aeioutrs"]


def test_semantic_search_embeds_new_text_and_disconnect_removes_vectors_even_when_off(company):
    company.app.close()
    app = build(company.config, embedder=WordEmbedder())
    scheduler = Scheduler(company.config.db_path, app.store, {"slack": lambda: company.slack},
                          embed=app.embed)
    assert scheduler.run_once() is True     # text stored while it was off was waiting in the queue
    app.close()

    def vectors():
        with closing(sqlite3.connect(company.config.db_path)) as db:
            return db.execute("SELECT count(*) FROM dense_chunks").fetchone()[0]
    assert vectors() == 3
    company.app = build(company.config)     # switched off again
    company.app.store.forget_source("slack")
    assert vectors() == 0


def test_the_index_is_tidied_after_a_sync_and_a_sync_can_write_in_between(company, monkeypatch):
    app, now = company.app, datetime.now(UTC)

    def add(number, container):
        app.store.apply(SyncBatch("slack", now, items=[
            Item(f"slack:msg:{number}", "slack", container, "message", "note", f"retry note {number}",
                 now, now, ASHA)]))

    def segments(container):
        with closing(app.store.read()) as db:
            return db.execute("SELECT count(*) FROM lexical_segments WHERE container = ?",
                              (container,)).fetchone()[0]
    for number in range(5):
        add(number, PAYMENTS)
        add(100 + number, LEADS)
    before = {who: company.search(who, "retry note")["results"] for who in (company.asha, company.ben)}
    assert segments(PAYMENTS) > 1 and segments(LEADS) > 1

    opened, read = [], app.store.read
    monkeypatch.setattr(app.store, "read", lambda: opened.append(read()) or opened[-1])
    steps = app.tidy()
    next(steps)
    with pytest.raises(sqlite3.ProgrammingError):       # an open snapshot would keep the log from emptying
        opened[0].execute("SELECT 1")
    monkeypatch.undo()
    assert sorted([segments(PAYMENTS) == 1, segments(LEADS) == 1]) == [False, True]
    assert {who: company.search(who, "retry note")["results"] for who in before} == before
    for number in range(200, 210):      # a writer that never stops must not keep the run going
        add(number, PAYMENTS)
        add(number + 100, LEADS)
    assert len(list(steps)) == 1
    assert "slack:msg:200" in company.found(company.asha, "retry note 200")
    assert "slack:msg:100" not in company.found(company.ben, "retry note 100", ALL)

    company.scheduler = cli.make_scheduler(app)
    assert "tidy" in {job.kind for job in company.scheduler.status()}


def test_search_goes_on_and_says_so_when_the_reranker_is_on_but_missing(company):
    before = company.found(company.ben, "retry")
    assert "degraded" not in company.search(company.ben, "retry", Grant())
    company.app.close()
    company.config.rerank = True
    company.app = build(company.config)
    after = company.search(company.ben, "retry", Grant())
    assert {r["ref"] for r in after["results"]} == before == PUBLIC
    assert "reranker" in after["degraded"]


def test_the_reranker_sees_only_readable_text_up_to_its_depth(company):
    seen = []

    class Reranker:
        name = "fake"

        def scores(self, query, texts):
            seen.append(texts)
            return [0.0] * len(texts)
    for depth, expected in ((30, 2), (1, 1)):
        company.app.close()
        company.config.rerank_depth = depth
        company.app = build(company.config, reranker=Reranker())
        assert "degraded" not in company.search(company.ben, "retry", ALL)
        assert len(seen.pop()) == expected


def test_the_administrator_can_list_container_ids(company, capsys):
    company.config.save()
    assert cli.main(["--home", str(company.config.home), "containers"]) == 0
    assert f"{LEADS}  channel  leads  private" in capsys.readouterr().out


def test_a_slack_export_is_imported_only_for_channels_the_app_is_in(tmp_path, monkeypatch, capsys):
    slack = fake.FakeSlack()
    slack.channel("CPUB", "payments", ["UBOT", "UASHA"])
    day = [{"type": "message", "user": "UASHA", "text": "queue plan",
            "ts": fake.ts(fake.NOW - timedelta(days=3))}]
    files = {"users.json": [fake.person("UASHA", "Asha")],
             "channels.json": [{"id": "CPUB", "name": "payments", "members": ["UASHA"]}],
             "groups.json": [{"id": "CPRIV", "name": "leads", "members": ["UASHA"]}],
             "payments/2026-11-27.json": day, "leads/2026-11-27.json": day}
    with zipfile.ZipFile(tmp_path / "export.zip", "w") as archive:
        for name, value in files.items():
            archive.writestr(zipfile.ZipInfo(name, (2026, 11, 30, 10, 0, 0)), json.dumps(value))
    config = Config(tmp_path, server_id="server-a", sources={"slack": True})
    config.save()
    config.save_secret("slack", "xoxb-1")
    monkeypatch.setattr(cli, "make_connector", lambda config, source, secret: slack.connector())
    run = ["--home", str(tmp_path), "import-slack"]

    assert cli.main([*run, str(tmp_path)]) == 1
    assert "not a file" in capsys.readouterr().err
    assert cli.main([*run, str(tmp_path / "export.zip")]) == 0
    assert "Imported 1 messages. Skipped 1 channels" in capsys.readouterr().out
    with closing(sqlite3.connect(config.db_path)) as db:
        assert db.execute("SELECT container_id FROM items").fetchall() == [("slack:channel:CPUB",)]


def linear_company(home, hidden):
    """Ben reads team Pay. Everything that involves the private team Sec is there only if `hidden`."""
    now = datetime.now(UTC)
    pay, sec, them = "linear:team:pay", "linear:team:sec", "linear:user:ben"

    def issue(n, team, key, body="ledger", **kw):
        id = f"linear:issue:{n}"
        return Item(id, "linear", team, "issue", f"Ledger {n}", body, now, now, them,
                    f"https://linear.app/x/issue/{key}", id, "Todo", {"key": key} | kw)

    def reply(n, root, team):
        return Item(f"linear:comment:{n}", "linear", team, "comment", "Comment", "ledger reply", now, now,
                    them, None, f"linear:issue:{root}")
    items = [issue(1, pay, "PAY-1", assignee=them, priority="High"), issue(2, pay, "PAY-2"),
             issue(3, pay, "PAY-3"), issue(4, pay, "PAY-4"), reply(1, 1, pay), reply(2, 9, pay)]
    if hidden:
        items += [issue(9, sec, "SEC-9", "Replaces PAY-1"), issue(8, sec, "PAY-2"), reply(3, 3, sec)]

    def tie(src, rel, dst):
        return Link(f"linear:issue:{src}", rel, f"linear:issue:{dst}", "recorded", (f"linear:issue:{src}",))
    links = [tie(2, "supersedes", 1), tie(3, "duplicates", 1), tie(4, "duplicates", 9),
             tie(4, "supersedes", 9)]
    if hidden:
        links += [tie(9, "supersedes", 2), tie(9, "duplicates", 1)]
    config = Config(home, server_id="server-a", extra_tools=True)
    app = build(config)
    app.store.apply(SyncBatch(
        "linear", now, items=items, links=links,
        principals=[Principal(them, "linear", "user", "Ben", "ben@example.com", True)],
        containers=[Container(pay, "linear", "team", "Pay", Acl("restricted", frozenset({them}), now)),
                    Container(sec, "linear", "team", "Sec", Acl("restricted", frozenset(), now))]))
    tokens = AgentTokens(config.db_path, "server-a")
    _, token = tokens.issue(app.store.person_for_email("ben@example.com"), "agent", ALL)
    return app, app.server(token_session(tokens, lambda: token))


def test_no_reply_field_tells_a_hidden_item_from_a_missing_one(tmp_path):
    calls = [("search_context", {"queries": ["ledger"], "limit": 25}),
             ("search_context", {"queries": ["SEC-9"]}),
             *(("read_source", {"ref": ref}) for ref in (
                 "linear:issue:1", "PAY-1", "PAY-2", "PAY-3", "PAY-4", "linear:comment:2", "SEC-9",
                 "https://linear.app/x/issue/SEC-9", "linear:issue:9")),
             ("read_source", {"ref": "PAY-3", "thread": True}), ("get_history", {"entity": "PAY-1"})]

    async def ask(server):
        async with Client(server) as client:
            return [await client.call_tool(name, arguments) for name, arguments in calls]
    worlds = []
    for hidden in (True, False):
        home = tmp_path / str(hidden)
        home.mkdir()
        app, server = linear_company(home, hidden)
        replies = anyio.run(ask, server)
        app.close()
        worlds.append([re.sub(r'"(result_id|created|updated|at)": ?"[^"]*"', "", r.content[0].text)
                       for r in replies])
    assert worlds[0] == worlds[1]
    assert not any("SEC" in text or "issue:9" in text for text in worlds[0])

    first = json.loads(replies[2].content[0].text)["parts"][0]
    assert first["superseded_by"] == ["linear:issue:2"] and first["assignees"] == ["Ben"]
    assert first["key"] == "PAY-1" and first["in_thread"] is True
    assert "duplicate_of" not in str(replies[6].structured_content)


def test_a_guessed_channel_id_does_not_move_a_short_passage(tmp_path):
    """If it did, the passage would tell which hidden channel a message names."""
    now, channel, ben = datetime.now(UTC), "slack:channel:CPAY", "slack:user:UBEN"
    filler = "Nothing of interest is written here. " * 15

    async def ask(server):
        async with Client(server) as client:
            reply = await client.call_tool("search_context", {"queries": ["ledger CSECRET", "<#CSECRET>"]})
            return [r["text"] for r in reply.structured_content["results"]]
    shown = []
    for named in ("CSECRET", "COTHERS"):
        home = tmp_path / named
        home.mkdir()
        config = Config(home, server_id="server-a", long_passages=0, short_passage_chars=150)
        app = build(config)
        app.store.apply(SyncBatch(
            "slack", now, principals=[Principal(ben, "slack", "user", "Ben", "ben@example.com", True)],
            containers=[Container(channel, "slack", "private_channel", "#pay",
                                  Acl("restricted", frozenset({ben}), now))],
            items=[Item("slack:msg:CPAY/1", "slack", channel, "message", "Ben",
                        f"The ledger. {filler} See <#{named}> now. {filler}", now, now, ben)]))
        tokens = AgentTokens(config.db_path, "server-a")
        _, token = tokens.issue(app.store.person_for_email("ben@example.com"), "agent", ALL)
        shown.append(anyio.run(ask, app.server(token_session(tokens, lambda token=token: token))))
        app.close()
    assert shown[0] == shown[1] and "ledger" in shown[0][0] and len(shown[0][0]) <= 200
