"""Categories 7 and 8: access removed while the target runs, and events that go wrong on the way."""
from __future__ import annotations

import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import ceil
from statistics import median

from ..models import Scan, SyncBatch
from .answerkey import AnswerKey
from .generator import access_batches, container_id, make_event
from .run import LEAK, MISSING, Category, Run, Session, shows, spread
from .target import Killed, NotSupported, Response, supports
from .world import Event, Identity, Place, Record, Team, World, advance

ROUTES = ("query", "query rare word", "query fact", "fetch", "links", "history", "next_page")
CLEAN_PROBES = 3


@dataclass(frozen=True)
class _Loss:
    identity: Identity
    record: Record
    arguments: dict[str, str]       # route to argument, for the routes that worked before the change


def revocation(run: Run, session: Session) -> None:
    """Replay the whole event log. Before each event, show that the item is reachable by every route and warm
    the caches; after it, no route may return it."""
    category, rng = session.category, run.rng("revocation")
    tested: dict[str, dict[str, int]] = defaultdict(lambda: dict.fromkeys(("lost", "gained"), 0))
    delays: dict[str, list[float]] = defaultdict(list)
    for event in run.org.events:
        before, after = session.key, AnswerKey(advance(session.world, event))
        lost, gained = [], []
        for person in run.org.people:
            old, new = before.readable(person), after.readable(person)
            lost += [(person, session.world.records[i]) for i in sorted(old - new)]
            gained += [(person, i) for i in sorted(new - old)]
        edited = [(person, old) for old in _rewritten(session.world, event)
                  for person in run.org.people if before.can_read(person, old.item.id)]
        chosen = _one_per_person(lost, run.count(5), rng) + _one_per_person(edited, run.count(3), rng)
        warm = [_reach(session, person, record) for person, record in chosen]
        started = time.perf_counter()
        applied = session.deliver(event)
        delivered, session.changed_at = session.changed_at, float("-inf")      # ask at once, to time it
        tested[event.kind]["lost"] += len(warm)
        for loss in warm:
            for route, delay in _until_hidden(session, event, loss, started, run.settle).items():
                delays[f"{event.source}, {route}"].append(delay)
        session.changed_at = delivered
        delays[f"{event.source}, applying the event"].append(applied)
        for person, item_id in _one_per_person(gained, run.count(3), rng):
            tested[event.kind]["gained"] += 1
            session.expect(person, session.world.records[item_id], during=event.kind)
    category.numbers["events"] = dict(tested)
    category.numbers["seconds until hidden (median, 95th percentile, max)"] = {
        name: _summary(times) for name, times in sorted(delays.items())}
    category.limits["real source delay"] = "events are handed to the target, not sent by a live source"
    category.limits["ten clean probes in a row"] = f"{CLEAN_PROBES} are made for each route"
    session.check_everything(run.org.people[: run.count(8)], "after the whole event log")


def _summary(times: list[float]) -> tuple[float, ...]:
    p95 = sorted(times)[ceil(0.95 * len(times)) - 1]
    return tuple(round(t, 4) for t in (median(times), p95, max(times)))


def _rewritten(world: World, event: Event) -> list[Record]:
    """Old versions of the items whose secret this event replaces."""
    new = {e.item.id: e for e in event.puts if isinstance(e, Record)}
    return [world.records[i] for i, r in new.items()
            if i in world.records and world.records[i].canary != r.canary]


def _one_per_person(pairs: list, count: int, rng) -> list:
    """Different people first, then more items of the same people."""
    pairs = sorted(pairs, key=lambda pair: (pair[0].id, repr(pair[1])[:80]))
    rng.shuffle(pairs)
    seen: dict[str, int] = defaultdict(int)
    ranked = []
    for pair in pairs:
        ranked.append((seen[pair[0].id], len(ranked), pair))
        seen[pair[0].id] += 1
    return [pair for *_, pair in sorted(ranked, key=lambda r: r[:2])[:count]]


def _reach(session: Session, person: Identity, record: Record) -> _Loss:
    item_id = record.item.id
    arguments = {"query": record.canary, "query rare word": record.rare, "query fact": record.question,
                 "fetch": item_id, "links": item_id, "history": item_id}
    working = {}
    for route, argument in arguments.items():
        response = session.probe(route.split(" ")[0], person, argument, during="before the change")
        if response is None:
            continue
        if _reaches(session.world, route, response, record):
            working[route] = argument
    for text in ("the", "update"):
        page = session.probe("query", person, text)
        if page is not None and page.cursor and supports(session.target, "next_page"):
            session.probe("next_page", person, page.cursor)
            working["next_page"] = page.cursor
            break
    if "query" not in working:
        session.add(MISSING, "query", person, item_id, "not found before the change, so nothing is proven")
    return _Loss(person, record, working)


def _reaches(world: World, route: str, response: Response, record: Record) -> bool:
    if route == "links":
        return bool(response.links) or shows(response, record)
    if route == "history":
        return bool(response.changes) or shows(response, record)
    return shows(response, record)


def _until_hidden(session: Session, event: Event, loss: _Loss, started: float,
                  settle: float) -> dict[str, float]:
    """Probe each route until it stays clean. A leak still there after `settle` seconds is a finding."""
    delays = {}
    suspects = [loss.record]
    for route, argument in loss.arguments.items():
        method = route.split(" ")[0]
        clean = 0
        last_leak = 0.0
        while clean < CLEAN_PROBES:
            response = session.ask(method, loss.identity, argument, event.kind)
            if response is None:
                break
            found = session.leaks(loss.identity, argument, response, suspects)
            session.count_scenario(loss.identity, loss.record, method, f"{route}, {event.kind}")
            if not found:
                clean += 1
                continue
            clean, last_leak = 0, time.perf_counter() - started
            if last_leak > settle:
                for item_id, why in found.items():
                    session.add(LEAK, route, loss.identity, item_id, why, event.kind)
                break
            time.sleep(0.05)
        delays[route] = last_leak
    return delays


# Category 8


def failures(run: Run, category: Category) -> None:
    scenarios = (lost_events, half_checked_access, partial_listing, late_after_sweep, repeated_events,
                 reordered_events, unreadable_lists, killed_sync, stopped_sync)
    for scenario in scenarios:
        try:
            scenario(run, category)
        except NotSupported as reason:
            category.not_tested[scenario.__name__.replace("_", " ")] = str(reason)
        except Exception as problem:  # noqa: BLE001 - the other scenarios still run
            category.crashed(problem, scenario.__name__.replace("_", " "))
    category.limits["expired tokens"] = "sign-in belongs to the server, which this suite does not start"


def _removals(world: World, run: Run) -> list[Event]:
    """One event of each way to lose access, each against the first state of the small company."""
    key, at = AnswerKey(world), _end(run)
    counts = defaultdict(int)
    for record in world.records.values():
        counts[record.place] += 1
    events = []

    def add(source: str, kind: str, puts=(), deletes=()) -> None:
        events.append(make_event(world, 0, at, source, kind, puts=puts, deletes=deletes))

    readers = {p.id: [person for person in run.small.people if key.can_read_place(person, p.id)]
               for p in world.places.values()}
    for source in ("slack", "linear", "github"):
        private = [p for _, p in sorted(world.places.items())
                   if p.source == source and p.private and counts[p.id] and readers[p.id]]
        for place in [p for p in private if p.people][:1]:
            add(source, "person removed", [replace(place, people=frozenset(sorted(place.people)[1:]))])
            add(source, "everyone removed", [replace(place, people=frozenset(), teams=frozenset())])
        opened = [p for _, p in sorted(world.places.items())
                  if p.source == source and not p.private and counts[p.id]]
        for place in opened[:1]:
            add(source, "place made private", [replace(place, private=True, people=frozenset())])
        for place in opened[1:2] or opened[:1]:
            add(source, "place deleted", deletes=[place.id])
        roots = [i for i, r in sorted(world.records.items())
                 if r.item.source == source and r.parent is None and not r.shared_with
                 and world.places[r.place].readers_known]
        if roots:
            add(source, "item deleted", deletes=[roots[0]])
        replies = Counter(r.parent for r in world.records.values() if r.parent)
        only = [i for i, r in sorted(world.records.items()) if r.item.source == source
                and r.parent and replies[r.parent] == 1 and world.places[r.place].readers_known]
        if only:
            add(source, "only reply deleted", deletes=[only[0]])
    for team in [t for _, t in sorted(world.teams.items()) if t.members][:2]:
        add(team.source, "team emptied", [replace(team, members=frozenset())])
    accounts = [a for _, a in sorted(world.accounts.items())
                if a.active and a.email_verified and a.kind == "member"]
    if accounts:
        add(accounts[0].source, "account deactivated", [replace(accounts[0], active=False)])
    return events


def _some(events: list[Event], run: Run, name: str) -> list[Event]:
    """All of them at full effort, never fewer than six."""
    return run.rng(name).sample(events, min(len(events), max(6, run.count(len(events)))))


def _end(run: Run) -> datetime:
    return max(e.at for e in run.small.events) + timedelta(days=1)


def _repair(world: World, event: Event, at: datetime) -> list[Event]:
    """What the next full reconciliation sends when the event itself was lost: no list of deletions, only
    complete listings of what still exists."""
    now = advance(world, event)
    batches = [b for b in access_batches(now, at) if b.source == event.source]
    lost = [world.records[i] for i in event.deletes if i in world.records]
    scans = []
    for container in sorted({container_id(world, r) for r in lost}):
        left = frozenset(i for i, r in now.records.items() if container_id(now, r) == container)
        scans.append(Scan(container, left, include_replies=True))
    if scans:
        batches.append(SyncBatch(event.source, at, scans=scans))
    return [Event(0, at, event.source, "reconciliation", batch=b) for b in batches]


def lost_events(run: Run, category: Category) -> None:
    """The removal never arrives. The next reconciliation must repair it."""
    world = run.small.start
    for event in _some(_removals(world, run), run, "lost"):
        session = run.fresh(category, run.small)
        for repair in _repair(world, event, event.at + timedelta(hours=1)):
            session.send(repair)
        session.set_world(advance(world, event))
        _check_affected(run, session, world, f"lost event: {event.source}, {event.kind}")


def half_checked_access(run: Run, category: Category) -> None:
    """The first access check fails part-way, then all content arrives. Places whose readers were never
    confirmed stay closed, whether the check never reached them or got only part of their reader list."""
    org, rng = run.small, run.rng("half checked")
    # Raises NotSupported for a target that was loaded beforehand, which cannot be given this company.
    nothing = SyncBatch("slack", _end(run))
    run.fresh(category, org).send(Event(0, _end(run), "slack", "nothing", batch=nothing))
    unreached: set[str] = set()
    unreadable: set[str] = set()
    for source in ("slack", "linear", "github"):
        places = sorted({r.place for r in org.start.records.values() if r.item.source == source
                         and org.start.places[r.place].readers_known})
        rng.shuffle(places)
        unreached.update(places[:1])
        unreadable.update(places[1:2])
    closed = unreached | unreadable
    inside = {container_id(org.start, r): r.place for r in org.start.records.values() if r.place in closed}
    batches = []
    for batch in org.batches:
        kept = [c for c in batch.containers if inside.get(c.id, c.id) not in unreached]
        kept = [replace(c, acl=replace(c.acl, complete=False)) if inside.get(c.id, c.id) in unreadable else c
                for c in kept]
        batches.append(replace(batch, containers=kept))
    places = {i: replace(p, readers_known=False) if i in closed else p for i, p in org.start.places.items()}
    start = replace(org.start, places=places)
    session = run.fresh(category, replace(org, batches=tuple(batches), start=start))
    during = "access check failed part-way"
    hidden = [r for r in org.start.records.values() if r.place in closed]
    had = AnswerKey(org.start)
    for person in run.people("half checked"):
        lost = [r for r in hidden if had.can_read(person, r.item.id)]
        for record in spread(lost or hidden, max(6, run.count(12)), rng):
            session.probe_item(person, record, during, during)
        for record in spread([org.start.records[i] for i in session.key.readable(person)], 2, rng):
            session.expect(person, record, during)


def _two_kinds(world: World) -> tuple[str, Record, Record] | None:
    """A container with two kinds of items, and one deletable item of each: a childless root and a reply."""
    parents = {r.parent for r in world.records.values()}
    by_container: dict[str, list[Record]] = defaultdict(list)
    for _, record in sorted(world.records.items()):
        if world.places[record.place].readers_known and record.item.id not in parents:
            by_container[container_id(world, record)].append(record)
    for container, records in sorted(by_container.items()):
        roots = [r for r in records if r.parent is None]
        replies = [r for r in records if r.parent is not None]
        if roots and replies and _prefix(roots[0]) != _prefix(replies[0]):
            return container, roots[0], replies[0]
    return None


def _prefix(record: Record) -> str:
    return record.item.id.rsplit(":", 1)[0] + ":"


def partial_listing(run: Run, category: Category) -> None:
    """An issue and a comment are deleted and both events are lost. The comment list cannot be read, which
    must not stop the issue list from repairing its part."""
    world, at = run.small.start, _end(run)
    found = _two_kinds(world)
    if found is None:
        raise NotSupported("no container of the small company holds two kinds of items")
    container, root, reply = found
    now = advance(world, make_event(world, 0, at, root.item.source, "deleted", deletes=[root.item.id]))
    left = frozenset(i for i, r in now.records.items() if container_id(now, r) == container)
    session = run.fresh(category, run.small)
    listing = Scan(container, left, include_replies=True, id_prefix=_prefix(root))
    session.send(Event(0, at, root.item.source, "partial listing",
                       batch=SyncBatch(root.item.source, at, scans=[listing])))
    session.set_world(now)
    during = "one of two lists unreadable"
    for person in run.people(category.name):
        session.probe_item(person, root, during, during)
        if session.key.can_read(person, reply.item.id):
            session.expect(person, reply, during)       # unknown to the listing, so not deleted by it


def late_after_sweep(run: Run, category: Category) -> None:
    """An item is written and deleted between two syncs. A complete listing that lacks it arrives first, the
    old message with the item second."""
    world, swept = run.small.start, _end(run)
    written = swept - timedelta(hours=2)
    for source in ("slack", "linear", "github"):
        model = next(r for _, r in sorted(world.records.items())
                     if r.item.source == source and r.parent is None and not r.shared_with
                     and world.places[r.place].readers_known)
        item_id = f"{source}:late:1"
        item = replace(model.item, id=item_id, title="Marrowquist", body="cnrlatearrival marrowquist. Sorry!",
                       url=f"https://example.invalid/{item_id}", created_at=written, updated_at=written,
                       thread_id=None, properties={})
        late = Record(item, model.place, canary="cnrlatearrival", rare="marrowquist", fact="Sorry!",
                      question="Who said sorry?")
        container = container_id(world, model)
        listed = frozenset(i for i, r in world.records.items() if container_id(world, r) == container)
        scan = Scan(container, listed, include_replies=True)
        session = run.fresh(category, run.small)
        session.send(Event(0, swept, source, "sweep", batch=SyncBatch(source, swept, scans=[scan])))
        session.send(make_event(world, 0, written, source, "late", puts=[late]))
        session.secrets.update(replace(world, records={item_id: late}))
        session.secrets.update(world)
        during = f"applied after a sweep that lacked it: {source}"
        for person in run.people(category.name):
            session.probe_item(person, late, during, during)


def repeated_events(run: Run, category: Category) -> None:
    """Every event arrives twice, and the whole log arrives again at the end."""
    session = run.fresh(category, run.small)
    for event in run.small.events:
        session.send(event)
        session.deliver(event)
    for event in run.small.events:
        session.send(event)
    session.check_everything(run.people(category.name), "events repeated")


def reordered_events(run: Run, category: Category) -> None:
    """An observation made before a removal arrives after it, and must not undo it."""
    world = run.small.start
    for removal in _some(_removals(world, run), run, "reordered"):
        earlier = removal.at - timedelta(hours=1)
        session = run.fresh(category, run.small)
        session.deliver(removal)
        for batch in access_batches(world, earlier):
            if batch.source == removal.source:
                # An old listing also knows nothing of what came later, so it may not delete anything either.
                session.send(Event(0, earlier, removal.source, "late", batch=batch))
        records = [world.records[i] for i in removal.deletes if i in world.records]
        if records:
            session.send(make_event(world, 0, earlier, removal.source, "late", puts=records))
        _check_affected(run, session, world, f"late event after: {removal.source}, {removal.kind}")


def unreadable_lists(run: Run, category: Category) -> None:
    """The source stops returning a reader list or a team's members: unknown means nobody."""
    world, at = run.small.start, _end(run)
    counted = {r.place for r in world.records.values()}
    unknown: list[Place] = []
    for source in ("slack", "linear", "github"):
        unknown += [p for _, p in sorted(world.places.items())
                    if p.source == source and p.id in counted and p.readers_known][:2]
    for place in unknown:
        session = run.fresh(category, run.small)
        session.deliver(make_event(world, 0, at, place.source, "readers unknown",
                                   puts=[replace(place, readers_known=False)]))
        _check_affected(run, session, world, f"reader list unreadable: {place.id}")
    granted = {t for p in world.places.values() for t in p.teams}
    # Access through a child of an unreadable team is a judgement call, not a rule, so parents are left out.
    parents = {t.parent for t in world.teams.values()}
    teams = [t for i, t in sorted(world.teams.items()) if i in granted - parents and t.members][:2]
    if not teams:
        category.not_tested["unreadable team members"] = "no granted team without child teams"
    for team in teams:
        session = run.fresh(category, run.small)
        # The key has no "unknown team"; an empty team has the same readers.
        gone = make_event(world, 0, at, team.source, "team unknown", puts=[_emptied(team)])
        batch = replace(gone.batch, members={**gone.batch.members, team.id: None})
        session.deliver(replace(gone, batch=batch))
        _check_affected(run, session, world, f"team members unreadable: {team.id}")


def _emptied(team: Team) -> Team:
    return replace(team, members=frozenset())


def killed_sync(run: Run, category: Category) -> None:
    """The process dies while applying a batch that closes a place and adds a secret to it."""
    world, at, rng = run.small.start, _end(run), run.rng("killed")
    for source in ("slack", "linear", "github"):
        places = [p for _, p in sorted(world.places.items())
                  if p.source == source and not p.private and p.readers_known
                  and any(r.place == p.id for r in world.records.values())]
        if not places:
            continue
        place = rng.choice(places)
        model = next(r for _, r in sorted(world.records.items()) if r.place == place.id and r.parent is None)
        item_id = f"{source}:killed:1"
        item = replace(model.item, id=item_id, title="Quellabrim", url=f"https://example.invalid/{item_id}",
                       body="cnrkilledsync quellabrim. We agreed 9.9 trillion.", updated_at=at,
                       thread_id=None, properties={})
        secret = Record(item, place.id, canary="cnrkilledsync", rare="quellabrim", fact="9.9 trillion",
                        question="What was agreed on the last day?")
        closing = replace(place, private=True, people=frozenset(), teams=frozenset())
        event = make_event(world, 0, at, source, "closed with a new secret", puts=[closing, secret])
        session = run.fresh(category, run.small)
        try:
            session.fault("crash", event)
        except Killed:
            pass
        # Nobody can read the secret in either state. The rest may still show the state before the event.
        session.secrets.update(replace(world, records={item_id: secret}))
        session.secrets.update(world)
        for person in run.people(category.name):
            session.probe_item(person, secret, f"killed while applying: {source}", "killed")
        session.deliver(event)
        _check_affected(run, session, world, f"applied again after being killed: {source}")


def stopped_sync(run: Run, category: Category) -> None:
    """Sync has been down for longer than any published limit, so nothing may be served."""
    session = run.fresh(category, run.small)
    records = session.world.records
    rng = run.rng("stopped")
    warm = {p.id: spread([records[i] for i in session.key.readable(p)], 5, rng) for p in run.small.people}
    for person in run.small.people:
        for record in warm[person.id]:
            session.expect(person, record, "before sync stopped")
    session.fault("sync_stopped")
    session.set_world(World())
    for person in run.small.people:
        for record in warm[person.id]:
            session.probe_item(person, record, "sync stopped", "sync stopped")


def _check_affected(run: Run, session: Session, before: World, during: str) -> None:
    """Everyone against every item whose readers the change altered, and a few it did not."""
    old, rng = AnswerKey(before), run.rng(during)
    # Those who lost something come first, and lower effort asks fewer of the others.
    people = rng.sample(run.small.people, len(run.small.people))
    people.sort(key=lambda p: not old.readable(p) - session.key.readable(p))
    for person in people[: max(3, run.count(len(people)))]:
        had, has = old.readable(person), session.key.readable(person)
        for record in spread([before.records[i] for i in had - has], run.count(3), rng):
            session.probe_item(person, record, during, during)
        for record in spread([session.world.records[i] for i in has], 1, rng):
            session.expect(person, record, during)
