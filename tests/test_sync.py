import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from indexer.connectors.http import RateLimited
from indexer.connectors.slack import SlackError
from indexer.dense import EmbedReport
from indexer.models import SyncBatch
from indexer.ports import Unfinished
from indexer.sync import TIDY_WORK, Scheduler, describe_error, forget_jobs

START = datetime(2026, 12, 26, 9, tzinfo=UTC)
SECRET = "xoxb-secret"


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


class FakeStore:
    def __init__(self):
        self.applied = []
        self.cursors = {}
        self.synced = []

    def record_sync(self, source, at):
        self.synced.append((source, at))

    def apply(self, batch):
        self.applied.append(batch)
        if batch.cursor:
            self.cursors[batch.source] = batch.cursor

    def incarnation(self, container_id):
        return 1

    def reply_threads(self, container_id):
        return set()

    def cursor(self, source):
        return self.cursors.get(source)


class FakeConnector:
    def __init__(self, source, clock):
        self.source, self.clock = source, clock
        self.calls = []
        self.fail = set()
        self.error = RuntimeError(f"bad token {SECRET}")

    def sync(self, cursor, incarnation, reply_threads):
        self.calls.append(("content", cursor))
        yield SyncBatch(self.source, self.clock(), cursor="c1")
        if "content" in self.fail:
            raise self.error
        yield SyncBatch(self.source, self.clock(), cursor="c2")

    def access(self, sweep=True):
        self.calls.append(("sweep" if sweep else "access", None))
        if "access" in self.fail:
            raise self.error
        yield SyncBatch(self.source, self.clock())


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def slack(clock):
    return FakeConnector("slack", clock)


def make(tmp_path, store, clock, *connectors, **kwargs):
    kwargs.setdefault("jitter", lambda: 0.0)
    return Scheduler(tmp_path / "index.db", store, {c.source: (lambda c=c: c) for c in connectors},
                     clock=clock, **kwargs)


def row(scheduler, source, kind):
    return next(s for s in scheduler.status() if (s.source, s.kind) == (source, kind))


def test_first_run_reads_access_before_content_and_saves_the_cursor(tmp_path, store, clock, slack):
    make(tmp_path, store, clock, slack).run_due()
    assert slack.calls == [("access", None), ("content", None)]
    assert store.cursor("slack") == "c2"


def test_content_waits_for_the_first_access_check_but_not_for_a_perfect_one(tmp_path, store, clock, slack):
    slack.fail = {"access"}
    scheduler = make(tmp_path, store, clock, slack)
    assert scheduler.run_due(("content",)) == 0
    assert slack.calls == []
    scheduler.run_due()
    assert [kind for kind, _ in slack.calls] == ["access", "content"]
    assert row(scheduler, "slack", "access").failures == 1


def test_jobs_run_on_their_own_intervals(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    slack.calls.clear()
    scheduler.run_due()
    assert slack.calls == []
    clock.advance(minutes=5)
    scheduler.run_due()
    assert slack.calls == [("content", "c2")]
    clock.advance(minutes=10)
    scheduler.run_due()
    assert slack.calls[1:] == [("access", None), ("content", "c2")]


def test_failure_backs_off_and_recovery_resets_it(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    slack.fail = {"content"}
    clock.advance(minutes=5)
    waits = []
    for _ in range(4):
        scheduler.run_due()
        status = row(scheduler, "slack", "content")
        waits.append((status.next_due - clock()).total_seconds())
        clock.now = status.next_due
    assert waits == [30, 60, 120, 240]
    assert status.failures == 4
    slack.fail = set()
    scheduler.run_due()
    status = row(scheduler, "slack", "content")
    assert (status.failures, status.last_error) == (0, None)


def test_access_retries_stay_well_inside_the_published_limit(tmp_path, store, clock, slack):
    slack.fail = {"access"}
    scheduler = make(tmp_path, store, clock, slack)
    for _ in range(20):
        scheduler.run_due()
        status = row(scheduler, "slack", "access")
        clock.now = status.next_due
    assert status.next_due - status.last_attempt <= timedelta(minutes=15)


@pytest.mark.parametrize("hint", [
    ("retry_after", 900), ("retry_at", (START + timedelta(minutes=20)).timestamp())])
def test_a_source_that_names_its_wait_is_respected(tmp_path, store, clock, hint):
    github = FakeConnector("github", clock)
    scheduler = make(tmp_path, store, clock, github)
    scheduler.run_due()
    github.fail = {"content"}
    setattr(github.error, *hint)
    clock.advance(minutes=5)
    scheduler.run_due()
    assert row(scheduler, "github", "content").next_due == clock() + timedelta(seconds=900)


def test_slacks_wait_for_one_method_does_not_delay_its_content_job(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    slack.fail = {"content"}
    slack.error.retry_at = (clock() + timedelta(hours=4)).timestamp()
    clock.advance(minutes=5)
    scheduler.run_due()
    status = row(scheduler, "slack", "content")
    assert status.next_due - clock() == timedelta(seconds=30)
    assert "requests are allowed again from 13:00:00 UTC" in status.last_error


@pytest.mark.parametrize("kind, longest", [("access", timedelta(minutes=15)), ("sweep", timedelta(hours=1))])
@pytest.mark.parametrize("name", ["retry_after", "retry_at"])
def test_a_named_wait_never_holds_back_the_reader_checks(tmp_path, store, clock, slack, kind, longest, name):
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    slack.fail = {"access"}     # the fake's sweep reads access too
    wait = 4 * 3600
    setattr(slack.error, name, wait if name == "retry_after" else (clock() + timedelta(days=1)).timestamp())
    scheduler.run_once(sweep=True)
    assert row(scheduler, "slack", kind).failures == 1
    assert row(scheduler, "slack", kind).next_due - clock() <= longest


def test_failed_content_keeps_the_batches_that_arrived(tmp_path, store, clock, slack):
    slack.fail = {"content"}
    make(tmp_path, store, clock, slack).run_due()
    assert store.cursor("slack") == "c1"


def test_one_broken_source_does_not_stop_another(tmp_path, store, clock, slack):
    github = FakeConnector("github", clock)
    github.fail = {"access", "content"}
    make(tmp_path, store, clock, github, slack).run_due()
    assert store.cursor("slack") == "c2"


def test_a_connector_that_cannot_be_built_is_a_failure_not_a_crash(tmp_path, store, clock):
    def broken():
        raise ValueError(SECRET)
    scheduler = Scheduler(tmp_path / "index.db", store, {"slack": broken}, clock=clock)
    scheduler.run_due()
    assert row(scheduler, "slack", "access").last_error == "ValueError"


def test_errors_never_carry_message_text(tmp_path, store, clock, slack, caplog):
    slack.fail = {"access"}
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    assert row(scheduler, "slack", "access").last_error == "RuntimeError"
    assert SECRET not in caplog.text
    assert SECRET.encode() not in b"".join(p.read_bytes() for p in tmp_path.iterdir())


def test_http_errors_show_their_status_code(tmp_path, store, clock, slack):
    import httpx
    request = httpx.Request("GET", f"https://api.example/{SECRET}")
    slack.error = httpx.HTTPStatusError("no", request=request, response=httpx.Response(403, request=request))
    slack.fail = {"access"}
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    assert row(scheduler, "slack", "access").last_error == "HTTPStatusError 403"


def test_batches_from_another_source_are_refused(tmp_path, store, clock, slack):
    slack.access = lambda sweep: iter([SyncBatch("github", clock())])
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due(("access",))
    assert store.applied == []
    assert row(scheduler, "slack", "access").failures == 1


def test_status_survives_a_restart(tmp_path, store, clock, slack):
    make(tmp_path, store, clock, slack).run_due()
    assert row(make(tmp_path, store, clock, slack), "slack", "content").last_success == START


def test_two_processes_do_not_run_the_same_job(tmp_path, store, clock, slack):
    first, second = make(tmp_path, store, clock, slack), make(tmp_path, store, clock, slack)
    seen = []

    def access(sweep):
        seen.append(second.run_due(["access"]))
        yield SyncBatch("slack", clock())
    slack.access = access
    first.run_due(["access"])
    assert seen == [0]


def test_a_crashed_process_frees_its_job_after_the_lease(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)

    def die(sweep):
        raise KeyboardInterrupt
        yield
    slack.access, original = die, slack.access
    with pytest.raises(KeyboardInterrupt):
        scheduler.run_due(["access"])
    slack.access = original
    assert scheduler.run_due(["access"]) == 0
    clock.advance(minutes=3)
    assert scheduler.run_due(["access"]) == 1


def test_embedding_drains_the_queue_and_reports_failure(tmp_path, store, clock, slack):
    waiting = [5, 9, 0]         # it may grow: an import can add text faster than the model reads it
    scheduler = make(tmp_path, store, clock, slack, embed=lambda limit: EmbedReport(4, waiting.pop(0)))
    scheduler.run_due()
    assert waiting == []
    assert row(scheduler, "local", "embed").last_success == START


def test_embedding_that_makes_no_progress_stops(tmp_path, store, clock, slack):
    reports = [EmbedReport(3, 7), EmbedReport(0, 7, "TimeoutError")]
    scheduler = make(tmp_path, store, clock, slack, embed=lambda limit: reports.pop(0))
    scheduler.run_due()
    assert reports == [] and row(scheduler, "local", "embed").failures == 1


def test_tidying_runs_after_content_and_again_when_due(tmp_path, store, clock, slack):
    seen = []

    def tidy():
        for container in ("a", "b"):
            seen.append((container, len(store.applied)))
            yield
    scheduler = make(tmp_path, store, clock, slack, tidy=tidy)
    scheduler.run_due()
    assert seen == [("a", 3), ("b", 3)]         # one access batch and two content batches came first
    assert row(scheduler, "local", "tidy").last_success == START
    scheduler.run_due()
    assert len(seen) == 2
    clock.advance(minutes=6)
    scheduler.run_due()
    assert len(seen) == 2
    clock.advance(hours=1)
    scheduler.run_due()
    assert len(seen) == 4


def test_the_end_of_a_first_import_makes_tidying_due_at_once(tmp_path, store, clock, slack):
    runs = []
    scheduler = make(tmp_path, store, clock, slack, tidy=lambda: iter([runs.append(1)]))
    scheduler.run_due(["access", "tidy"])       # a server's first tidying finds nothing to do yet
    clock.advance(minutes=1)
    scheduler.run_due(["content"])
    scheduler.run_due(["tidy"])
    assert len(runs) == 2
    clock.advance(minutes=6)
    scheduler.run_due(["content"])              # not again after a later one
    scheduler.run_due(["tidy"])
    assert len(runs) == 2


def test_a_database_error_while_tidying_is_reported(tmp_path, store, clock, slack):
    def tidy():
        yield
        raise sqlite3.OperationalError("disk I/O error")
    scheduler = make(tmp_path, store, clock, slack, tidy=tidy)
    assert scheduler.run_once() is False
    assert row(scheduler, "local", "tidy").failures == 1


def test_sync_succeeds_while_another_process_tidies(tmp_path, store, clock, slack):
    inner = []

    def tidy():
        inner.append(make(tmp_path, store, clock, slack, tidy=lambda: iter(())).run_once())
        yield
    assert make(tmp_path, store, clock, slack, tidy=tidy).run_once() is True
    assert inner == [True]


def test_tidying_pauses_by_the_work_done_not_by_the_number_of_steps(tmp_path, store, clock, monkeypatch):
    pauses = []
    scheduler = make(tmp_path, store, clock, tidy=lambda: iter([None] * 200))
    monkeypatch.setattr(scheduler._stop, "wait", lambda seconds: pauses.append(seconds))
    assert scheduler.run_once() is True
    assert pauses == []

    def slow():
        for _ in range(3):
            time.sleep(1.5 * TIDY_WORK)
            yield
    scheduler = make(tmp_path, store, clock, tidy=slow)
    monkeypatch.setattr(scheduler._stop, "wait", lambda seconds: pauses.append(seconds))
    scheduler.run_once()
    assert len(pauses) == 3


def test_tidying_stops_between_two_containers(tmp_path, store, clock):
    started, steps = threading.Event(), []

    def tidy():
        for step in range(1000):
            steps.append(step)
            started.set()
            time.sleep(0.01)
            yield
    scheduler = make(tmp_path, store, clock, tidy=tidy)
    scheduler.start()
    assert started.wait(5)
    scheduler.stop()
    assert len(steps) < 1000 and row(scheduler, "local", "tidy").failures == 0


def test_run_once_ignores_the_schedule_and_can_pick_a_source(tmp_path, store, clock, slack):
    github = FakeConnector("github", clock)
    scheduler = make(tmp_path, store, clock, github, slack)
    scheduler.run_due()
    slack.calls.clear()
    github.calls.clear()
    assert scheduler.run_once("slack") is True
    assert slack.calls == [("access", None), ("content", "c2")]
    assert github.calls == []
    slack.fail = {"access"}
    assert scheduler.run_once("slack") is False


def test_a_slow_backfill_does_not_block_access_sync(tmp_path, store, clock, slack):
    """The published limit depends on this: a first Slack import can take hours."""
    release, started, access_again = threading.Event(), threading.Event(), threading.Event()

    def slow(cursor, incarnation, reply_threads):
        started.set()
        release.wait(10)
        yield SyncBatch("slack", clock(), cursor="done")
    slack.sync = slow
    original = slack.access

    def access(sweep):
        if started.is_set():
            access_again.set()
        return original(sweep)
    slack.access = access
    scheduler = make(tmp_path, store, clock, slack, tick=0.01)
    scheduler.start()
    try:
        assert started.wait(10)
        clock.advance(minutes=15)
        assert access_again.wait(10)
    finally:
        release.set()
        scheduler.stop()


def test_events_are_applied_as_they_arrive_and_a_dropped_stream_is_reopened(tmp_path, store, clock, slack):
    opened, second = [], threading.Event()

    def listen(stop):
        opened.append(1)
        yield SyncBatch("slack", clock(), cursor=f"event{len(opened)}")
        if len(opened) == 1:
            raise ConnectionError
        second.set()
        stop.wait(10)
    slack.listen = listen
    scheduler = make(tmp_path, store, clock, slack, listen=["slack"], tick=0.01)
    scheduler.run_due(["access"])
    scheduler.start()
    try:
        for _ in range(500):
            clock.advance(seconds=1)
            if second.wait(0.01):
                break
        assert second.is_set()
    finally:
        scheduler.stop()
    assert {"event1", "event2"} <= {b.cursor for b in store.applied}


def test_stopping_is_not_a_failure(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due(["access"])

    def sync(cursor, incarnation, reply_threads):
        scheduler._stop.set()
        yield SyncBatch("slack", clock())
    slack.sync = sync
    scheduler.run_due(["content"])
    status = row(scheduler, "slack", "content")
    assert (status.failures, status.last_success) == (0, None)


def test_a_one_off_sync_does_not_wait_on_the_event_stream(tmp_path, store, clock, slack):
    def listen(stop):
        raise AssertionError("must not be opened")
        yield
    slack.listen = listen
    assert make(tmp_path, store, clock, slack, listen=["slack"]).run_once() is True


def test_the_full_sweep_runs_daily_and_on_request(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    assert "sweep" not in [kind for kind, _ in slack.calls]
    assert scheduler.run_once("slack") is True
    assert "sweep" not in [kind for kind, _ in slack.calls]
    assert scheduler.run_once("slack", sweep=True) is True
    assert [kind for kind, _ in slack.calls].count("sweep") == 1
    clock.advance(days=1)
    scheduler.run_due()
    assert [kind for kind, _ in slack.calls].count("sweep") == 2


def test_linear_is_swept_hourly(tmp_path, store, clock, slack):
    linear = FakeConnector("linear", clock)
    scheduler = make(tmp_path, store, clock, linear)
    scheduler.run_due()
    clock.advance(minutes=59)
    scheduler.run_due()
    assert "sweep" not in [kind for kind, _ in linear.calls]
    clock.advance(minutes=1)
    scheduler.run_due()
    assert [kind for kind, _ in linear.calls].count("sweep") == 1


def test_each_source_keeps_one_connector_between_runs(tmp_path, store, clock, slack):
    built = []
    scheduler = Scheduler(tmp_path / "index.db", store, {"slack": lambda: built.append(1) or slack},
                          clock=clock)
    scheduler.run_once()
    scheduler.run_once()
    assert built == [1]


def test_an_import_that_used_its_time_budget_continues_at_once(tmp_path, store, clock, slack):
    def sync(cursor, incarnation, reply_threads):
        clock.advance(minutes=10)
        yield SyncBatch("slack", clock(), cursor="half")
    slack.sync = sync
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    assert row(scheduler, "slack", "content").next_due == clock()


def test_a_disconnected_source_is_no_longer_synced_by_a_running_server(tmp_path, store, clock, slack):
    clock.now = datetime.now(UTC)
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    assert forget_jobs(tmp_path / "index.db", "slack") is True
    slack.calls.clear()
    clock.advance(days=2)
    assert scheduler.run_due() == 0 and slack.calls == []


def test_a_source_cannot_be_forgotten_while_it_syncs(tmp_path, store, clock, slack):
    clock.now, answers = datetime.now(UTC), []

    def access(sweep):
        answers.append(forget_jobs(tmp_path / "index.db", "slack"))
        yield SyncBatch("slack", clock())
    slack.access = access
    make(tmp_path, store, clock, slack).run_due(["access"])
    assert answers == [False]


def test_callers_see_the_due_time_not_how_late_or_long_a_run_was(tmp_path, store, clock, slack):
    def sync(cursor, incarnation, reply_threads):
        clock.advance(seconds=100)      # as if a channel few people can open were busy
        yield SyncBatch("slack", clock(), cursor="x")
    slack.sync = sync
    clock.advance(seconds=42)
    make(tmp_path, store, clock, slack).run_due()
    assert store.synced == [("slack", START)]


def test_a_failed_run_and_access_syncs_do_not_count_as_synced(tmp_path, store, clock, slack):
    slack.fail = {"content"}
    make(tmp_path, store, clock, slack).run_due()
    assert store.synced == []


def test_nothing_is_stored_after_the_source_was_disconnected_mid_run(tmp_path, store, clock, slack):
    clock.now = datetime.now(UTC)
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due(["access"])
    store.applied.clear()

    def sync(cursor, incarnation, reply_threads):
        clock.advance(minutes=-5)       # as after a long sleep: the lease has run out
        scheduler._renew("slack", "content")
        assert forget_jobs(tmp_path / "index.db", "slack") is True
        yield SyncBatch("slack", clock(), cursor="late")
    slack.sync = sync
    scheduler.run_due(["content"])
    assert store.applied == []


def test_a_quiet_job_keeps_its_lease(tmp_path, store, clock, slack, monkeypatch):
    monkeypatch.setattr("indexer.sync.HEARTBEAT", 0.01)
    clock.now, answers = datetime.now(UTC), []

    def access(sweep):
        clock.advance(minutes=-5)
        time.sleep(0.05)                # the lease now ends in the past
        clock.advance(minutes=5)
        deadline = time.monotonic() + 10
        while not answers or answers[-1] is not False:
            assert time.monotonic() < deadline
            time.sleep(0.02)
            with scheduler._db() as db:
                until = db.execute("SELECT lease_until FROM sync_jobs WHERE kind = 'access'").fetchone()[0]
            answers.append(until <= clock().timestamp())
        yield SyncBatch("slack", clock())
    slack.access = access
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due(["access"])
    assert answers[-1] is False


def test_stopping_frees_jobs_that_are_still_blocked(tmp_path, store, clock, slack):
    entered, release = threading.Event(), threading.Event()

    def access(sweep):
        entered.set()
        release.wait(10)
        yield SyncBatch("slack", clock())
    slack.access = access
    scheduler = make(tmp_path, store, clock, slack, tick=0.01)
    scheduler.start()
    assert entered.wait(10)
    scheduler.stop(timeout=0.05)
    assert forget_jobs(tmp_path / "index.db", "slack") is True
    release.set()


def test_an_unfinished_run_is_shown_and_does_not_slow_the_others_down(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)
    scheduler.run_due()
    first = row(scheduler, "slack", "content").last_success

    def sync(cursor, incarnation, reply_threads):
        yield SyncBatch("slack", clock(), cursor="partly")
        raise Unfinished("slack: everything else was done, but not C9 (fatal_error)")
    slack.sync = sync
    for tries in (1, 2, 3, 4):
        clock.advance(minutes=6)
        seen = store.synced[-1][1]
        assert scheduler.run_due(["content"]) == 1
        assert store.synced[-1][1] > seen        # one hidden channel must not freeze the time all see
        job = row(scheduler, "slack", "content")
        assert (job.failures, job.last_success) == (tries, first)
        assert job.last_error == "slack: everything else was done, but not C9 (fatal_error)"
        assert job.next_due - clock() <= timedelta(minutes=5)
    assert scheduler.run_once("slack") is False


def test_an_unfinished_sweep_is_tried_again_within_the_hour(tmp_path, store, clock, slack):
    scheduler = make(tmp_path, store, clock, slack)

    def access(sweep):
        yield SyncBatch("slack", clock())
        raise Unfinished("slack: not C9")
    slack.access = access
    scheduler.run_once("slack", sweep=True)
    assert row(scheduler, "slack", "sweep").next_due - clock() == timedelta(hours=1)


@pytest.mark.parametrize("error", [RateLimited("GET /private", START.timestamp() + 1200, 429), None])
def test_a_rate_limit_is_called_one_with_the_time_requests_are_allowed_again(error):
    if error is None:
        error = SlackError("conversations.history", "ratelimited")
        error.retry_at = START.timestamp() + 1200
    until = START + timedelta(minutes=20)
    assert describe_error(error) == f"rate limited; requests are allowed again from {until:%H:%M:%S} UTC"


def test_a_rate_limit_without_a_time_and_a_missing_permission_are_named():
    assert describe_error(SlackError("auth.test", "ratelimited")) == "rate limited"
    denied = SlackError("users.list", "missing_scope", "users:read")
    assert describe_error(denied) == "SlackError: missing permission users:read"
