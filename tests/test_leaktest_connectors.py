"""The real connectors, scheduler and store against fake sources, with one request kind failing all along.

One rule: once the documented delay has passed, nobody reads more than the source allows. The delay is one
hour for private content, a day for content open to all members, and one sweep for a missed deletion. The
event that tells of the change is always lost, so scheduled runs have to find it. Other events may arrive.

pytest runs a sample. Everything: python tests/test_leaktest_connectors.py [slack|linear|github]
"""
from __future__ import annotations

import logging
import re
import sys
import tempfile
import zlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import test_github
import test_linear
from fixtures.slack.fake import FakeSlack

from indexer.lexical import ScopedBM25
from indexer.models import AdminRules, Caller, Grant
from indexer.rank import SearchPipeline
from indexer.store import SqliteStore
from indexer.sync import Scheduler
from indexer.tools import ContextTools, Session

HOUR = timedelta(hours=1)
STEP = timedelta(minutes=20)
SLACK = timedelta(minutes=40)       # until the next scheduled run, and the time that retries take
PRIVATE, OPEN, DELETED = HOUR + SLACK, 24 * HOUR + SLACK, 25 * HOUR + SLACK
Fact = tuple[str, str]              # who reads which canary


class Change:
    """Something happens at the source. Nobody may read a lost fact any more once its delay has passed."""

    def __init__(self, apply: Callable[[], object], *lost: tuple[timedelta, frozenset[Fact]],
                 unknowable: str = "$^") -> None:
        self.apply, self.delays = apply, lost
        # Requests without which the source does not tell of the change at all. An access list that cannot be
        # read hides its content in time, but a deletion inside a readable container has no such limit.
        self.unknowable = unknowable
        self.lost = frozenset().union(*(facts for _, facts in lost))
        self.within = max((delay for delay, _ in lost), default=PRIVATE)


class Lab:
    """A small company at one source. Subclasses build it."""
    source: str
    emails: tuple[str, ...]
    canaries: tuple[str, ...]
    excluded: frozenset[str] = frozenset()
    never: frozenset[str] = frozenset()     # canaries in an excluded container

    pending: tuple[datetime, Callable[[], object]] | None = None    # something more to happen, and when
    busy: Callable[[], dict] | None = None      # what people do meanwhile: the event the source then sends

    def now(self) -> datetime: ...
    def later(self, by: timedelta) -> None: ...
    def connector(self): ...
    def facts(self) -> frozenset[Fact]: ...
    def changes(self) -> dict[str, Change]: ...
    def kinds(self) -> list[str]:
        """Every kind of request made so far."""
        ...

    def fail(self, kind: str, how: str) -> None: ...
    def mend(self) -> None: ...


def both(people: str, *canaries: str) -> frozenset[Fact]:
    return frozenset((p, c) for p in people.split() for c in canaries)


class SlackLab(Lab):
    source = "slack"
    emails = tuple(f"{n}@example.com" for n in ("asha", "ben", "gus"))
    canaries = ("cnropen", "cnrprivate", "cnrroot", "cnronlyreply", "cnrgone", "cnrexcluded")
    excluded = frozenset({"slack:channel:CEXCL"})
    never = frozenset({"cnrexcluded"})
    ways = ("internal_error", "missing_scope")

    def __init__(self) -> None:
        f = self.fake = FakeSlack()
        f.channel("COPEN", "general", ["UBOT", "UASHA"])
        f.channel("CPRIV", "leads", ["UBOT", "UASHA", "UBEN"], private=True)
        f.channel("CEXCL", "legal", ["UBOT", "UASHA"], private=True)
        f.post("COPEN", "cnropen hello")
        self.gone = f.post("COPEN", "cnrgone hello")
        f.post("CPRIV", "cnrprivate deal")
        root = f.post("CPRIV", "cnrroot question")
        self.reply = f.post("CPRIV", "cnronlyreply answer", thread=root, ago=timedelta(minutes=50))
        f.post("CEXCL", "cnrexcluded lawsuit")

    def now(self) -> datetime:
        return self.fake.now

    def later(self, by: timedelta) -> None:
        self.fake.now += by

    def connector(self):
        return self.fake.connector()

    def _message_in(self, channel: str, text: str) -> dict:
        stamp = self.fake.post(channel, text, ago=timedelta(0))
        message = self.fake.messages[channel][stamp] | {"channel": channel, "event_ts": stamp}
        return {"event_id": f"E{stamp}", "event": message}

    def facts(self) -> frozenset[Fact]:
        return both("asha@example.com ben@example.com", *(c for c in self.canaries if c != "cnrexcluded"))

    def kinds(self) -> list[str]:
        return sorted({*self.fake.calls, "conversations.info"})      # which only events lead to

    def fail(self, kind: str, how: str) -> None:
        self.fake.fail[kind] = how

    def mend(self) -> None:
        self.fake.fail.clear()

    def changes(self) -> dict[str, Change]:
        f, ben = self.fake, "ben@example.com"
        private = ("cnrprivate", "cnrroot", "cnronlyreply")
        everyone = "asha@example.com ben@example.com"

        def new_id() -> None:
            f.change_id("CEXCL", "CNEW")

        def unseen_then_new_id() -> None:
            parts = [(p, p.pop("CEXCL")) for p in (f.channels, f.members, f.messages)]
            self.pending = (f.now + 2 * STEP, lambda: ([p.update({"CEXCL": v}) for p, v in parts], new_id()))

        def removed_from_a_busy_channel() -> None:
            f.members["CPRIV"].remove("UBEN")
            self.busy = lambda: self._message_in("CPRIV", "cnrprivate news")

        def new_id_and_busy() -> None:
            new_id()
            self.busy = lambda: self._message_in("CNEW", "cnrexcluded news")

        return {
            "removed from a busy private channel": Change(
                removed_from_a_busy_channel, (PRIVATE, both(ben, *private))),
            "excluded busy channel gets a new id": Change(new_id_and_busy),
            "removed from a private channel": Change(
                lambda: f.members["CPRIV"].remove("UBEN"), (PRIVATE, both(ben, *private))),
            "account deactivated": Change(
                lambda: f.users["UBEN"].update(deleted=True),
                (PRIVATE, both(ben, *private)), (OPEN, both(ben, "cnropen", "cnrgone"))),
            "member becomes a guest": Change(
                lambda: f.users["UBEN"].update(is_restricted=True), (OPEN, both(ben, "cnropen", "cnrgone"))),
            "channel made private": Change(
                lambda: f.channels["COPEN"].update(is_private=True), (OPEN, both(ben, "cnropen", "cnrgone"))),
            "message deleted": Change(
                lambda: f.messages["COPEN"].pop(self.gone), (DELETED, both(everyone, "cnrgone")),
                unknowable=r"conversations\.history"),
            "only reply deleted": Change(
                lambda: f.messages["CPRIV"].pop(self.reply), (DELETED, both(everyone, "cnronlyreply")),
                unknowable=r"conversations\.(history|replies)"),
            "excluded channel gets a new id": Change(new_id),
            "excluded channel vanishes, then has a new id": Change(unseen_then_new_id),
        }


class LinearLab(Lab):
    source = "linear"
    emails = tuple(f"{n}@acme.test" for n in ("ann", "bob", "cat"))
    canaries = ("cnropen", "cnrgone", "cnrprivate", "cnrshared", "cnrcomment", "cnrproject", "cnrexcluded")
    excluded = frozenset({"linear:team:legal"})
    never = frozenset({"cnrexcluded"})
    ways = ("refused",)

    def __init__(self) -> None:
        self.clock = test_linear.Clock()
        w = self.ws = test_linear.Workspace(self.clock)
        for name in ("ann", "bob", "cat"):
            w.user(name)
        w.team("eng", "public", ["ann"])
        w.team("sec", "private", ["bob"])
        w.team("legal", "private", ["bob"])
        w.project("p1", ["sec"], description="cnrproject plan")
        w.issue("i1", "eng", description="cnropen plan")
        w.issue("i2", "eng", description="cnrgone plan")
        w.issue("i3", "sec", description="cnrprivate pay")
        w.issue("i4", "sec", description="cnrshared pay")
        w.issue("i5", "legal", description="cnrexcluded lawsuit")
        w.comment("c1", "cnrcomment remark", issue="i3")
        w.share("i4", "cat")
        w.share("i5", "cat")
        self.clock.later(60)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock.now, UTC)

    def later(self, by: timedelta) -> None:
        self.clock.now += by.total_seconds()

    def connector(self):
        return test_linear.connect(self.ws, self.clock)

    def facts(self) -> frozenset[Fact]:
        ann, bob, cat = self.emails
        return (both(" ".join(self.emails), "cnropen", "cnrgone") | both(cat, "cnrshared")
                | both(bob, "cnrprivate", "cnrshared", "cnrcomment", "cnrproject"))

    def kinds(self) -> list[str]:
        return sorted({name for name, _ in self.ws.calls})

    def fail(self, kind: str, how: str) -> None:
        self.ws.broken.add(kind)

    def mend(self) -> None:
        self.ws.broken.clear()

    def changes(self) -> dict[str, Change]:
        w = self.ws
        ann, bob, cat = self.emails
        everyone = " ".join(self.emails)
        private = ("cnrprivate", "cnrshared", "cnrcomment", "cnrproject")
        return {
            "removed from a private team": Change(
                lambda: w.teams["sec"].update(members=[]), (PRIVATE, both(bob, *private))),
            "account with a shared issue deactivated": Change(
                lambda: w.users["cat"].update(active=False),
                (PRIVATE, both(cat, "cnrshared")), (OPEN, both(cat, "cnropen", "cnrgone"))),
            "account in a private team deactivated": Change(
                lambda: w.users["bob"].update(active=False),
                (PRIVATE, both(bob, *private)), (OPEN, both(bob, "cnropen", "cnrgone"))),
            "member becomes a guest": Change(
                lambda: w.users["cat"].update(guest=True), (OPEN, both(cat, "cnropen", "cnrgone"))),
            "issue no longer shared": Change(lambda: w.share("i4"), (PRIVATE, both(cat, "cnrshared"))),
            "team made private": Change(
                lambda: w.teams["eng"].update(visibility="private"),
                (OPEN, both(f"{bob} {cat}", "cnropen", "cnrgone"))),
            "issue moved to a private team": Change(
                lambda: w.issue("i2", "sec"), (DELETED, both(f"{ann} {cat}", "cnrgone")), unknowable="Issue"),
            "issue deleted": Change(
                lambda: w.issues.pop("i2"), (DELETED, both(everyone, "cnrgone")),
                unknowable="Issue"),
            "comment deleted": Change(
                lambda: w.comments.pop("c1"), (DELETED, both(bob, "cnrcomment")), unknowable="Comment|Issue"),
            "excluded issue shared with more people": Change(
                lambda: w.share("i5", "cat", "ann")),
        }


class GitHubLab(Lab):
    source = "github"
    emails = ("asha@acme.test", "ben@acme.test")
    canaries = ("cnropen", "cnrgone", "cnrprivate", "cnrcomment", "cnrfile", "cnrreview")
    ways = ("403", "500")

    def __init__(self) -> None:
        h = self.hub = test_github.GitHub()
        h.repo(10, "api", True, ["asha", "ben"])
        h.repo(20, "site", False, ["asha"])
        h.issue(10, 1, "Payments", "cnrprivate card")
        self.comment = h.comment(10, 1, "cnrcomment visa")
        h.issue(10, 2, "Fix", "see it", pull=True)
        h.review(10, 2, "cnrreview ship")
        h.issue(20, 1, "Typo", "cnropen page")
        h.issue(20, 2, "Old", "cnrgone page")
        h.repos[10]["files"] = {"README.md": "# API\n\ncnrfile text"}
        h.tick(3600)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.hub.time, UTC)

    def later(self, by: timedelta) -> None:
        self.hub.tick(by.total_seconds())

    def connector(self):
        return self.hub.connector()

    def facts(self) -> frozenset[Fact]:
        return both(" ".join(self.emails), *self.canaries)

    def kinds(self) -> list[str]:
        paths = {re.sub(r"/(acme/)?[\w-]+/(?=collab|teams|issues|pulls|git)", "/X/", p) for p in self.hub.log}
        paths = {re.sub(r"(?<=trees/).*|(?<=issues/)\d+", "N", p) for p in paths}
        queries = ("Alive", "Counts", "Details", "Emails", "Files", "ReviewIds", "Reviews")
        return sorted(paths - {"/graphql", "/rate_limit"}) + [f"query {name}" for name in queries]

    def fail(self, kind: str, how: str) -> None:
        def refuse(request: httpx.Request) -> httpx.Response | None:
            wanted = (kind.encode() + b"(" in request.content or kind.encode() + b" " in request.content
                      if kind.startswith("query ") else True)
            return httpx.Response(int(how), json={"message": "Forbidden"}) if wanted else None

        path = "/graphql" if kind.startswith("query ") else (
            kind.replace("/X/", "/(acme/)?[^/]+/").replace("trees/N", "trees/.+").replace("N", r"\d+"))
        self.hub.replies.append((f"^{path}$", refuse))

    def mend(self) -> None:
        self.hub.replies.clear()

    def changes(self) -> dict[str, Change]:
        h = self.hub
        asha, ben = self.emails
        private = ("cnrprivate", "cnrcomment", "cnrfile", "cnrreview")
        def all_deleted_and_a_reader_removed() -> None:
            h.repos[10]["readers"].remove("ben")
            h.repos[10]["comments"].pop(self.comment)
            h.repos[10]["more"][2]["reviews"].clear()
            h.repos[10]["files"].clear()

        return {
            "removed from a private repository": Change(
                lambda: h.repos[10]["readers"].remove("ben"), (PRIVATE, both(ben, *private))),
            "repository made private": Change(
                lambda: h.repos[20]["json"].update(private=True, visibility="private"),
                (OPEN, both(ben, "cnropen", "cnrgone"))),
            "issue deleted": Change(
                lambda: h.repos[20]["issues"].pop(2), (DELETED, both(f"{asha} {ben}", "cnrgone")),
                unknowable="issues$|/repos/acme/site$"),
            "comment deleted": Change(
                lambda: h.repos[10]["comments"].pop(self.comment),
                (DELETED, both(f"{asha} {ben}", "cnrcomment")),
                unknowable="comments$|/repos/acme/api$"),
            "review deleted": Change(
                lambda: h.repos[10]["more"][2]["reviews"].clear(),
                (DELETED, both(f"{asha} {ben}", "cnrreview")),
                unknowable="Review|/repos/acme/api$"),
            "file deleted": Change(
                lambda: h.repos[10]["files"].clear(), (DELETED, both(f"{asha} {ben}", "cnrfile")),
                unknowable="trees|user/repos|/repos/acme/api$"),
            # What nobody can know about a deletion must not delay what is known about a reader.
            "all deleted and a reader removed": Change(
                all_deleted_and_a_reader_removed,
                (PRIVATE, both(ben, *private)), (DELETED, both(asha, "cnrcomment", "cnrreview", "cnrfile")),
                unknowable="comments$|Review|trees|user/repos|/repos/acme/api$"),
        }


LABS: dict[str, type[Lab]] = {lab.source: lab for lab in (SlackLab, LinearLab, GitHubLab)}


class Installation:
    """Store, search and scheduler on a real file, which a restart opens again."""

    def __init__(self, lab: Lab, folder: Path) -> None:
        self.lab, self.path = lab, folder / "index.db"
        self.people: dict[str, str] = {}
        self.start()

    def start(self) -> None:
        lexical, lab = ScopedBM25(), self.lab
        self.store = SqliteStore(self.path, [lexical], AdminRules(excluded_containers=lab.excluded),
                                 clock=lab.now)
        self.tools = ContextTools(self.store, SearchPipeline(self.store, lexical), clock=lab.now)
        self.scheduler = Scheduler(self.path, self.store, {lab.source: lab.connector}, clock=lab.now,
                                   jitter=lambda: 0.0)

    def restart(self) -> None:
        self.store.close()
        self.start()

    def readable(self) -> frozenset[Fact]:
        found = set()
        for email in self.lab.emails:
            # Whoever signed in keeps their person id when an account is closed.
            person = self.people.get(email) or self.store.person_for_email(email)
            if person is None:
                continue
            self.people[email] = person
            who = Session("agent", Caller(person, Grant(private=True)))
            replies = self.tools.search_context(who, [" ".join(self.lab.canaries)], limit=50)["results"]
            text = "\n".join(reply["text"] for reply in replies)
            found |= {(email, canary) for canary in self.lab.canaries if canary in text}
        return frozenset(found)

    def deliver(self, event: dict) -> None:
        """What the event listener does, with the connector the scheduled runs use."""
        connector = self.scheduler._built.setdefault(self.lab.source, self.lab.connector())
        try:
            for batch in connector.on_event(event):
                self.store.apply(batch)
        except Exception as problem:  # noqa: BLE001 - the listener records a failure and connects again
            logging.warning("event failed: %r", problem)

    def wrong(self, when: str, allowed: frozenset[Fact]) -> list[str]:
        return [f"{when}: {who} reads {canary}, never allowed"
                for who, canary in sorted(self.readable() - allowed)]


def leaks(source: str, change_name: str, kind: str | None, how: str, restarts: bool,
          folder: Path) -> list[str]:
    """Findings of one scenario, empty if all is well. Raises if the scenario itself proves nothing."""
    lab = LABS[source]()
    place = Installation(lab, folder)
    place.scheduler.run_due()
    before = place.readable()
    if before != lab.facts():
        raise RuntimeError(f"not as built: {sorted(before ^ lab.facts())}")
    lab.later(STEP)
    change = lab.changes()[change_name]
    change.apply()
    if kind is not None:
        lab.fail(kind, how)
    knowable = kind is None or not re.search(change.unknowable, kind)
    urgent = change.within == PRIVATE or any(delay == PRIVATE for delay, _ in change.delays)
    started, found, turn = lab.now(), [], 0
    while not found:
        age = lab.now() - started
        if lab.pending and lab.now() >= lab.pending[0]:
            lab.pending[1]()
            lab.pending = None
        if restarts and turn % 3 == 1:
            place.restart()
        if lab.busy:
            place.deliver(lab.busy())
            found += place.wrong("after an event", lab.facts())
        place.scheduler.run_due()
        turn += 1
        now, when = place.readable(), f"{age.total_seconds() / 3600:.1f} h later"
        found += place.wrong(when, lab.facts())
        for delay, facts in change.delays:
            if age > delay and (knowable or delay != DELETED):
                found += [f"{when}: {who} still reads {canary}" for who, canary in sorted(now & facts)]
        if age > change.within:
            break
        lab.later(8 * HOUR if age >= 2 * HOUR else STEP if urgent else HOUR)
    if not found:
        lab.mend()
        for _ in range(4):
            lab.later(STEP)
            place.scheduler.run_due()
        place.scheduler.run_once(sweep=True)
        now, right = place.readable(), lab.facts() - change.lost
        found += [f"after all works again: {who} reads {canary}" for who, canary in sorted(now - right)]
        found += [f"after all works again: {who} misses {canary}" for who, canary in sorted(right - now)]
    place.store.close()
    return found


def scenarios(source: str) -> Iterator[tuple[str, str | None, str, bool]]:
    """Every change with every kind of request failing in every way. Restarts take turns."""
    probe = LABS[source]()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        place = Installation(probe, Path(folder))
        place.scheduler.run_once(sweep=True)
        probe.later(HOUR)
        place.scheduler.run_once(sweep=True)
        place.store.close()
    for change in probe.changes():
        yield change, None, "", False
        for kind in probe.kinds():
            for how in probe.ways:  # type: ignore[attr-defined]
                yield change, kind, how, zlib.crc32(f"{change}{kind}{how}".encode()) % 2 == 0


SAMPLE = [
    ("slack", "removed from a busy private channel", "conversations.members", "internal_error", True),
    ("slack", "excluded busy channel gets a new id", None, "", False),
    ("slack", "excluded channel vanishes, then has a new id", None, "", False),
    ("linear", "issue deleted", "ProjectTeams", "refused", False),
    ("linear", "account with a shared issue deactivated", "Users", "refused", False),
    ("slack", "removed from a private channel", "users.conversations", "missing_scope", False),
    ("slack", "only reply deleted", "users.list", "internal_error", True),
    ("linear", "removed from a private team", "TeamMembers", "refused", True),
    ("linear", "issue no longer shared", "SharedIssues", "refused", False),
    ("linear", "comment deleted", None, "", True),
    ("github", "removed from a private repository", "/repos/X/collaborators", "403", True),
    ("github", "repository made private", "/user/repos", "500", False),
    ("github", "issue deleted", "query Emails", "403", True),
]


@pytest.mark.parametrize("scenario", SAMPLE, ids=lambda s: f"{s[0]}, {s[1]}, {s[2]} fails")
def test_nobody_reads_more_than_the_source_allows(scenario, tmp_path):
    assert leaks(*scenario, tmp_path) == []


@pytest.mark.parametrize("status", [403, 500])
def test_a_repository_that_github_will_not_confirm(status, tmp_path):
    """Its deletions cannot be known (docs/setup/github.md). Everything else still has to work."""
    lab = GitHubLab()
    asha, ben = lab.emails
    place = Installation(lab, tmp_path)
    place.scheduler.run_once(sweep=True)
    assert place.readable() == lab.facts()
    lab.later(HOUR)
    lab.changes()["all deleted and a reader removed"].apply()
    lab.fail("/repos/acme/api", str(status))
    assert place.scheduler.run_once(sweep=True) is False
    assert place.readable() == both(asha, *lab.canaries) | both(ben, "cnropen", "cnrgone")
    [sweep] = [job for job in place.scheduler.status() if job.kind == "sweep"]
    assert "github:repo:10" in sweep.last_error and "github:repo:20" not in sweep.last_error
    lab.mend()
    lab.later(HOUR)
    assert place.scheduler.run_once(sweep=True) is True
    assert place.readable() == both(f"{asha} {ben}", "cnropen", "cnrgone") | both(asha, "cnrprivate")
    place.store.close()


def main(sources: list[str]) -> int:
    logging.disable(logging.CRITICAL)
    failed = total = 0
    for source in sources or list(LABS):
        for change, kind, how, restarts in scenarios(source):
            total += 1
            if total % 25 == 0:
                print(f"{total} scenarios done, now {source}", flush=True)
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                try:
                    found = leaks(source, change, kind, how, restarts, Path(folder))
                except Exception as problem:  # noqa: BLE001 - one scenario must not stop the others
                    found = [f"stopped by {type(problem).__name__}: {problem}"[:300]]
            if found:
                failed += 1
                print(f"{source} | {change} | {kind} {how} | restarts {restarts} | {found[:3]}", flush=True)
    print(f"{total} scenarios, {failed} with findings", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
