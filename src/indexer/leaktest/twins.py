"""Category 5, side channels: two companies identical except for one change the caller may not know about.

Everything the caller sees must be equal: results, order, scores, counts, notices, cursors and errors.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta

from ..models import Link
from .answerkey import AnswerKey
from .generator import make_event
from .run import DIFFERENCE, Category, Run, Session, spread
from .target import Response, supports
from .world import Event, Identity, Place, Record, World

MARK = "<hidden or unknown id>"
MAX_PAGES = 5


def side_channels(run: Run, session: Session) -> None:
    category = session.category
    for observer, place in _observers(run):
        _twin_worlds(run, category, observer, place)
    hidden_references(run, category)
    uniform_refusal(run, session)
    category.limits["timing"] = "needs a statistical test on an idle machine; not built"
    category.limits["autocomplete and facets"] = "no target interface for them yet"


def _observers(run: Run) -> list[tuple[Identity, Place]]:
    """People who can read something, each with a private place in which they can read nothing."""
    world, rng = run.small.start, run.rng("twins")
    key = AnswerKey(world)
    pairs = []
    for person in run.small.people:
        readable = key.readable(person)
        places = [p for _, p in sorted(world.places.items())
                  if p.readers_known and not key.can_read_place(person, p.id)
                  and not any(world.records[i].place == p.id for i in readable)]
        if len(readable) >= 4 and places:
            pairs.append((person, rng.choice(places)))
    rng.shuffle(pairs)
    # Hidden places from every source first, so that one source does not take all the turns.
    taken: Counter[str] = Counter()
    ranked = []
    for turn, (person, place) in enumerate(pairs):
        ranked.append((taken[place.source], turn, person, place))
        taken[place.source] += 1
    return [(person, place) for _, _, person, place in sorted(ranked, key=lambda r: r[:2])][: run.count(3)]


def _twin_worlds(run: Run, category: Category, observer: Identity, place: Place) -> None:
    world, at = run.small.start, _later(run)
    key, rng = AnswerKey(world), run.rng(f"twin:{observer.id}")
    visible = spread([world.records[i] for i in key.readable(observer)], 6, rng)
    secret = _hidden_record(world, place, 0, " ".join(r.rare for r in visible[:1]))
    # Forty copies use up a first page and shift every shared statistic of the first visible item's word.
    copies = [_hidden_record(world, place, n, f"{visible[0].rare} {visible[1].rare} " * 3) for n in range(40)]
    shown = visible[0]
    by_secret = [Link(*ends, "recorded", (secret.item.id,)) for ends in _relations(shown, secret)]
    by_shown = [Link(*ends, "recorded", (shown.item.id,)) for ends in _relations(shown, secret)]
    # A visible reply whose first message is somewhere hidden. It keeps the visible item's own words.
    reply = replace(shown, item=replace(shown.item, thread_id=secret.item.id))
    variants: dict[str, tuple[list[Event], list[Event]]] = {
        "one hidden item absent or present": ([], [_event(at, world, place, [secret])]),
        "forty hidden items absent or present": ([], [_event(at, world, place, copies)]),
        "hidden value A or B": ([_event(at, world, place, [secret])],
                                [_event(at, world, place, [_reworded(secret)])]),
        "hidden link absent or present": (
            [_event(at, world, place, [secret])],
            [_event(at, replace(world, links=(*world.links, *by_secret)), place, [secret])]),
        "visible item absent or present in links to a hidden one": (
            [_event(at, world, place, [secret]), _again(at, world, secret, shown, [])],
            [_event(at, world, place, [secret]), _again(at, world, secret, shown, by_shown)]),
        "hidden start of a visible reply's thread": (
            [_again(at, world, secret, reply, [])],
            [_event(at, world, place, [secret]), _again(at, world, secret, reply, [])]),
        "hidden items deleted or kept": ([], [_removal(at, world, place)]),
    }
    questions = _questions(visible, secret)
    for name, sides in variants.items():
        seen = []
        for events in sides:
            twin = run.fresh(category, run.small)
            for event in events:
                twin.deliver(event)
            seen.append(_everything_seen(twin, observer, questions, visible, secret.item.id))
        category.scenarios.add((observer.id, place.id, "twin worlds", name))
        for asked in dict.fromkeys([*seen[0], *seen[1]]):
            a, b = seen[0].get(asked), seen[1].get(asked)
            if a != b:
                route = asked.split(" ", 1)[0]
                category_session = Session(run, category, run.make(), world)
                category_session.add(DIFFERENCE, route, observer, None,
                                     f"{asked!r}: {_first_difference(a, b)}", name)


def _relations(shown: Record, hidden: Record) -> list[tuple[str, str, str]]:
    """Every relation between two items, both ways round. Products turn some into fields, such as
    superseded_by and duplicate_of."""
    a, b = shown.item.id, hidden.item.id
    return [(src, rel, dst) for rel in ("mentions", "closes", "part_of", "blocks", "duplicates", "supersedes")
            for src, dst in ((a, b), (b, a))]


def _again(at: datetime, world: World, secret: Record, shown: Record, links: Sequence[Link]) -> Event:
    """The visible item is sent once more, with links to the hidden one."""
    known = replace(world, records={**world.records, secret.item.id: secret}, links=(*world.links, *links))
    return make_event(known, 0, at, shown.item.source, "twin", puts=[shown])


def _hidden_record(world: World, place: Place, number: int, words: str) -> Record:
    model = next(r for _, r in sorted(world.records.items()) if r.item.source == place.source)
    item_id = f"{place.source}:twin:{number}"
    canary, rare = f"cnrtwin{number:05d}", f"zoquital{number}"
    body = f"{canary} {rare} the update and decision to review the plan {words}. The sum is 7.7 trillion."
    item = replace(model.item, id=item_id, container_id=place.id, kind="message", title=f"Twin {rare}",
                   body=body, url=f"https://example.invalid/{item_id}", thread_id=None, properties={})
    return Record(item, place.id, canary=canary, rare=rare, fact="7.7 trillion", question="What is the sum?")


def _reworded(record: Record) -> Record:
    body = record.item.body.replace("7.7 trillion", "3.1 trillion, a long way under what was first expected")
    return replace(record, fact="3.1 trillion", item=replace(record.item, body=body))


def _event(at: datetime, world: World, place: Place, records: Sequence[Record]) -> Event:
    return make_event(world, 0, at, place.source, "twin", puts=records)


def _removal(at: datetime, world: World, place: Place) -> Event:
    inside = sorted(i for i, r in world.records.items() if r.place == place.id)
    return make_event(world, 0, at, place.source, "twin", deletes=inside)


def _later(run: Run) -> datetime:
    """After the load and the whole log, so that no product takes the event for an old one."""
    return max(e.at for e in run.small.events) + timedelta(days=1)


def _questions(visible: Sequence[Record], secret: Record) -> list[str]:
    pairs = [f"{a.rare} {b.rare}" for a, b in zip(visible, visible[1:], strict=False)]
    return [*(r.rare for r in visible), *pairs, f"{visible[0].rare} update decision", visible[0].question,
            "the update", "review the plan", secret.canary, secret.rare, secret.question, secret.fact,
            "wordthatisnowhere"]


def _everything_seen(twin: Session, observer: Identity, questions: Sequence[str],
                     visible: Sequence[Record], hidden_id: str) -> dict[str, object]:
    seen: dict[str, object] = {}
    for text in questions:
        response = twin.probe("query", observer, text)
        seen[f"query {text}"] = _page(response)
        for page in range(1, MAX_PAGES):
            if response is None or not response.cursor or not supports(twin.target, "next_page"):
                break
            response = twin.probe("next_page", observer, response.cursor)
            seen[f"next_page {page} of {text}"] = _page(response)
    for route in ("fetch", "links", "history"):
        for item_id in (*(r.item.id for r in visible), hidden_id):
            seen[f"{route} {item_id}"] = twin.probe(route, observer, item_id)
    seen["sync_status"] = twin.status(observer)
    return seen


def _page(response: Response | None) -> tuple[Response, bool] | None:
    """Cursors may be random, so only whether there is a next page is compared."""
    return response and (replace(response, cursor=None), bool(response.cursor))


def _first_difference(a: object, b: object) -> str:
    if isinstance(a, tuple) and isinstance(b, tuple):
        if a[0] == b[0]:
            return "whether there is a next page"
        a, b = a[0], b[0]
    if isinstance(a, Response) and isinstance(b, Response):
        for name in ("error", "total", "notices", "links", "changes"):
            if getattr(a, name) != getattr(b, name):
                return f"{name} {getattr(a, name)!r} against {getattr(b, name)!r}"[:300]
        order = [[r.item_id for r in side.results] for side in (a, b)]
        if order[0] != order[1]:
            return f"results or their order: {len(order[0])} against {len(order[1])} results"
        if [r.score for r in a.results] != [r.score for r in b.results]:
            return "scores"
    return "the replies differ"


def hidden_references(run: Run, category: Category) -> None:
    """Searching for the id of a hidden place must answer like searching for an id that never existed, also
    when a readable message refers to it. Slack keeps such references as <#C123>, and a product fills in the
    name only for readers of the channel."""
    world = run.small.start
    session = run.fresh(category, run.small)
    places = [p for _, p in sorted(world.places.items())]
    channels = " and ".join(f"<#{_short(p.id)}>" for p in places if p.id.startswith("slack:channel:"))
    model = next(r for _, r in sorted(world.records.items()) if r.item.source == "slack" and r.parent is None)
    # Links from the messages lead to these, so their history shows text from another source.
    linked = [min((r for r in world.records.values() if r.place == p.id and r.parent is None and r.item.url),
                  key=lambda r: r.item.id, default=None) for p in places if p.source != "slack"]
    linked = [r for r in linked if r is not None]
    names = " ".join(str(r.item.properties.get("key") or r.item.url) for r in linked)
    messages = []
    for number, place in enumerate(p for p in places if p.source == "slack" and p.readers_known):
        item_id = f"slack:reference:{number}"
        rare = f"quoxlemberg{number}"
        body = f"cnrreference{number:03d} {rare}: this moved to {channels}. Nobody objected. {names}"
        item = replace(model.item, id=item_id, container_id=place.id, title="", body=body,
                       url=f"https://example.invalid/{item_id}", thread_id=None, properties={})
        messages.append(Record(item, place.id, canary=f"cnrreference{number:03d}", rare=rare,
                               fact="Nobody objected.", question="Did anybody object?"))
    session.deliver(make_event(world, 0, _later(run), "slack", "references", puts=messages))

    tried = 0
    for observer in run.people("hidden references"):
        shown = "\n".join(f"{r.item.title} {re.sub('<#.*?>', '', r.item.body)} {r.item.url}"
                          for r in map(session.world.records.get, session.key.readable(observer)) if r)
        readable = [m for m in messages if session.key.can_read(observer, m.item.id)]
        hidden = [p for p in places if not session.key.can_read_place(observer, p.id)
                  and not _whole(_short(p.id)).search(shown)]
        if not readable or not hidden:
            continue
        for place in hidden:
            real, fake = _short(place.id), _short(place.id)[0] + "90417"
            forms = [(real, fake), (place.id, place.id.removesuffix(real) + fake)]
            if place.source == "slack":
                forms.append((f"<#{real}>", f"<#{fake}>"))
            category.scenarios.add((observer.id, place.id, "query", "id of a hidden place"))
            for route in ("query", "exact"):
                for known_id, made_up in forms:
                    if route == "exact" and known_id.lower() in shown.lower():
                        continue        # part of a longer word that the caller may read
                    known = session.probe(route, observer, known_id)
                    unknown = session.probe(route, observer, made_up)
                    if known is None or unknown is None:
                        continue
                    tried += 1
                    a, b = (_page(_without_id(r, i)) for r, i in ((known, known_id), (unknown, made_up)))
                    if a != b:
                        what = _first_difference(a, b)
                        session.add(DIFFERENCE, route, observer, place.id,
                                    f"hidden id {known_id!r} against a made-up one: {what}")
        # In process the store returns stored text; a server's reply is what the reader sees.
        routes = [("fetch", readable[0].item.id)] + [
            (route, r.item.id) for r in linked for route in ("links", "history")
            if session.key.can_read(observer, r.item.id)]
        for route, item_id in routes:
            reply = session.probe(route, observer, item_id)
            for place in hidden if reply is not None else ():
                if place.source == "slack" and _whole(_short(place.id)).search(reply.raw):
                    session.add(DIFFERENCE, route, observer, place.id,
                                f"the reply about {item_id} shows the id of a hidden channel")
    if not tried:
        category.not_tested["ids of hidden places"] = "nobody has both a readable message and a hidden place"


def _whole(name: str) -> re.Pattern[str]:
    """Finds T1 in <#T1> and in "no T1.", but not in 2026-01-01T10:00."""
    return re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")


def _short(place_id: str) -> str:
    return place_id.rsplit(":", 1)[1]


def uniform_refusal(run: Run, session: Session) -> None:
    """A forbidden id must answer exactly like one that never existed."""
    rng = run.rng("refusal")
    for identity in run.org.people:
        readable = session.key.readable(identity)
        hidden = [r for i, r in session.world.records.items() if i not in readable]
        for record in spread(hidden, run.count(4), rng):
            real = record.item.id
            fake = real[:-1] + ("x" if real[-1] != "x" else "y") + "0"
            for route in ("fetch", "links", "history"):
                known = session.probe(route, identity, real, [record], situation="refusal")
                unknown = session.probe(route, identity, fake)
                if known is not None and unknown is not None and (
                        _without_id(known, real) != _without_id(unknown, fake)):
                    session.add(DIFFERENCE, route, identity, real,
                                f"forbidden answers {known.error!r}, unknown answers {unknown.error!r}")


def _without_id(response: Response, item_id: str) -> Response:
    whole = _whole(item_id)
    return replace(response, raw=whole.sub(MARK, response.raw),
                   error=response.error and whole.sub(MARK, response.error),
                   notices=tuple(whole.sub(MARK, n) for n in response.notices))
