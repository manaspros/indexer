"""Writes the synthetic company: people, places, items, traps and a log of events. See SPEC.md.

Three parts, in order: lowering (records to the batches a connector would send), the company, the events.
The small reader functions here only pick events that matter. The answer key is separate and shares no code.
"""
from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import accumulate, batched
from typing import NamedTuple

from ..models import Acl, Change, Container, Item, Link, Principal, SyncBatch
from .world import Account, Entry, Event, Identity, Org, Place, Record, Team, World, advance


class Size(NamedTuple):
    people: int
    teams: int
    places: int
    items: int


SIZES = {
    "tiny": Size(14, 6, 14, 160),
    "small": Size(30, 12, 40, 2_000),
    "medium": Size(200, 60, 600, 100_000),
    "large": Size(2_000, 500, 8_000, 2_000_000),
}
EVENT_COUNTS = {"tiny": 28, "small": 48, "medium": 90, "large": 160}
START = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
SOURCES = ("slack", "linear", "github")
ITEMS_PER_BATCH = 200


# Lowering

def container_id(world: World, record: Record) -> str:
    """The container that holds the record. Raises ValueError if a parent is missing: nobody may read it."""
    top = _top(world, record)
    return _issue_container_id(top.item.id) if _is_shared(top) else top.place


def load_batches(world: World, at: datetime) -> list[SyncBatch]:
    """The first sync. An item's links and changes travel in the item's own batch."""
    links = _links_by_evidence(world)
    changes: dict[str, list[Change]] = defaultdict(list)
    for change in world.changes:
        changes[change.item_id].append(change)
    batches = []
    for source in SOURCES:
        batches.append(_access_batch(world, at, source))
        items = (_settle(world, r).item for r in world.records.values() if r.item.source == source)
        for group in batched(items, ITEMS_PER_BATCH):
            batches.append(SyncBatch(
                source, at,
                items=list(group),
                links=list(dict.fromkeys(link for i in group for link in links.get(i.id, ()))),
                changes=[c for i in group for c in changes.get(i.id, ())],
            ))
    return batches


def access_batches(
    world: World, at: datetime, deleted_items: Iterable[str] = (), deleted_places: Iterable[str] = ()
) -> list[SyncBatch]:
    """A full reconciliation of access, one batch per source, without content."""
    items, places = sorted(set(deleted_items)), sorted(set(deleted_places))
    batches = []
    for source in SOURCES:
        batch = _access_batch(world, at, source)
        batch.deleted_items = [i for i in items if i.startswith(f"{source}:")]
        batch.deleted_containers = [p for p in places if p.startswith(f"{source}:")]
        batch.all_containers = frozenset(c.id for c in batch.containers)
        batches.append(batch)
    return batches


def make_event(
    world: World, seq: int, at: datetime, source: str, kind: str,
    puts: Sequence[Entry] = (), deletes: Sequence[str] = (),
) -> Event:  # fmt: skip
    """One change against `world`, the state before it, with the batch a connector would send for it."""
    gone = [i for i in deletes if i in world.records]
    deletes = (*deletes, *(i for i in _descendants(world, gone) if i not in deletes))
    draft = Event(seq, at, source, kind, tuple(puts), deletes, batch=SyncBatch(source, at))
    after = advance(world, draft)
    entries = [_settle(after, e) if isinstance(e, Record) else e for e in puts]
    entries += _followers(world, after, [e.item.id for e in entries if isinstance(e, Record)])
    if entries != list(puts):
        after = advance(world, replace(draft, puts=tuple(entries)))
    return replace(draft, puts=tuple(entries), batch=_event_batch(world, after, draft, entries))


def _event_batch(world: World, after: World, draft: Event, entries: list[Entry]) -> SyncBatch:
    teams = [e for e in entries if isinstance(e, Team)]
    records = [e for e in entries if isinstance(e, Record)]
    sent = [after.records[r.item.id] for r in records if r.item.id in after.records]
    removed = [r for i, r in world.records.items() if i not in after.records] if draft.deletes else []
    links = _links_by_evidence(after) if sent else {}
    return SyncBatch(
        draft.source, draft.at,
        containers=_event_containers(after, draft.at, entries),
        principals=[_principal(e) for e in entries if isinstance(e, Account | Team)],
        members=_changed_members(world, after, teams),
        items=[r.item for r in sent],
        links=list(dict.fromkeys(link for r in sent for link in links.get(r.item.id, ()))),
        deleted_items=[r.item.id for r in removed],
        deleted_containers=[i for i in draft.deletes if i in world.places]
        + _emptied_issue_containers(world, after, [*sent, *removed]),
    )


def _event_containers(after: World, at: datetime, entries: list[Entry]) -> list[Container]:
    """Changed places, the shared issues inside them, and the containers of shared issues that were sent."""
    places = {e.id: e for e in entries if isinstance(e, Place) and e.id in after.places}
    shared = {e.item.id: e for e in entries if isinstance(e, Record) and _is_shared(e)}
    if any(p.source == "linear" for p in places.values()):
        shared |= {i: r for i, r in after.records.items() if _is_shared(r) and r.place in places}
    alive = [r for i, r in shared.items() if i in after.records and r.place in after.places]
    containers = [_place_container(p, at) for p in places.values()]
    return containers + [_issue_container(after, r, at) for r in alive]


def _changed_members(world: World, after: World, teams: list[Team]) -> dict[str, list[str] | None]:
    """Member lists of the changed teams, and of the parents that gained or lost one of them."""
    ids: dict[str, None] = {}
    for team in teams:
        old = world.teams.get(team.id)
        ids[team.id] = None
        if old is None or old.parent != team.parent:
            ids |= dict.fromkeys(p for p in (old and old.parent, team.parent) if p in after.teams)
    return {i: _member_list(after, i) for i in ids}


def _emptied_issue_containers(world: World, after: World, records: list[Record]) -> list[str]:
    def shared_in(state: World, item_id: str) -> bool:
        return item_id in state.records and _is_shared(state.records[item_id])

    ids = [r.item.id for r in records]
    return [_issue_container_id(i) for i in ids if shared_in(world, i) and not shared_in(after, i)]


def _followers(world: World, after: World, sent: list[str]) -> list[Record]:
    """Replies and comments that change place or container because a record above them was changed."""
    followers = []
    for item_id in _descendants(world, sent):
        if item_id in sent or item_id not in after.records:
            continue
        old = world.records[item_id]
        new = _settle(after, after.records[item_id])
        if (new.place, new.item.container_id) != (old.place, container_id(world, old)):
            followers.append(new)
    return followers


def _descendants(world: World, item_ids: Iterable[str]) -> list[str]:
    found: dict[str, None] = {}
    level = set(item_ids)
    while level:
        below = [i for i, r in world.records.items() if r.parent in level and i not in found]
        found |= dict.fromkeys(below)
        level = set(below)
    return list(found)


def _top(world: World, record: Record) -> Record:
    seen = set()
    while record.parent is not None:
        if record.item.id in seen or record.parent not in world.records:
            raise ValueError(f"no top record above {record.item.id}")
        seen.add(record.item.id)
        record = world.records[record.parent]
    return record


def _settle(world: World, record: Record) -> Record:
    """The record with the place and container that `world` gives it."""
    place, container = _top(world, record).place, container_id(world, record)
    if (record.place, record.item.container_id) == (place, container):
        return record
    return replace(record, place=place, item=replace(record.item, container_id=container))


def _is_shared(record: Record) -> bool:
    return bool(record.shared_with) and record.parent is None and record.item.source == "linear"


def _issue_container_id(item_id: str) -> str:
    return f"linear:issue-access:{item_id}"


def _links_by_evidence(world: World) -> dict[str, list[Link]]:
    """Links per evidence item, without those that point to something deleted."""
    found: dict[str, list[Link]] = defaultdict(list)
    known = (world.records, world.accounts, world.teams)
    for link in world.links:
        ends_exist = all(any(end in ids for ids in known) for end in (link.src, link.dst))
        if ends_exist and all(e in world.records for e in link.evidence):
            for item_id in link.evidence:
                found[item_id].append(link)
    return found


def _access_batch(world: World, at: datetime, source: str) -> SyncBatch:
    teams = [t for t in world.teams.values() if t.source == source]
    children: dict[str, list[str]] = defaultdict(list)
    for team in teams:
        if team.parent is not None:
            children[team.parent].append(team.id)
    containers = [_place_container(p, at) for p in world.places.values() if p.source == source]
    if source == "linear":
        shared = [r for r in world.records.values() if _is_shared(r) and r.place in world.places]
        containers += [_issue_container(world, r, at) for r in shared]
    accounts = [a for a in world.accounts.values() if a.source == source]
    return SyncBatch(
        source, at,
        containers=containers,
        principals=[_principal(e) for e in (*accounts, *teams)],
        members={t.id: sorted(t.members) + sorted(children[t.id]) for t in teams},
    )


def _member_list(world: World, team_id: str) -> list[str]:
    children = sorted(t.id for t in world.teams.values() if t.parent == team_id)
    return sorted(world.teams[team_id].members) + children


def _acl(place: Place, at: datetime, extra: frozenset[str] = frozenset()) -> Acl:
    mode = "restricted" if place.private or place.kind == "dm" else "members"
    return Acl(mode, place.people | place.teams | extra, at, place.readers_known)


def _place_container(place: Place, at: datetime) -> Container:
    url = f"https://{place.source}.example/place/{place.id}"
    return Container(place.id, place.source, place.kind, place.name, _acl(place, at), url)


def _issue_container(world: World, issue: Record, at: datetime) -> Container:
    place = world.places[issue.place]
    acl, own_id = _acl(place, at, issue.shared_with), _issue_container_id(issue.item.id)
    return Container(own_id, "linear", "issue", "Shared issue", acl, issue.item.url, frozenset({place.id}))


def _principal(entry: Account | Team) -> Principal:
    if isinstance(entry, Team):
        return Principal(entry.id, entry.source, "group", entry.name)
    return Principal(
        entry.id, entry.source, "user", entry.name, entry.email, entry.email_verified,
        is_member=entry.kind == "member", active=entry.active,
    )  # fmt: skip


# Words

FIRST_NAMES = (
    "Mira Tobin Anselka Joren Pella Ravik Sunna Darro Ilse Kaveh Noemi Oskel Tamsin Yorick Zelda Bram "
    "Celeste Dunya Edvin Farida Gideon Hanka Ivo Jessamy Kolya Lunete Marek Nadira Orrin Petra Quill "
    "Rosalba Stellan Thandi Ulric Vesna Wendel Xanthe Ysolde Zubin Aldo Brisa Corin Delphi Emeka Freya "
    "Goran Hestia Imre Juno"
).split()
LAST_NAMES = (
    "Talvorn Brackwill Ostvale Quennel Marrowby Dunleith Farrowek Hollin Istrand Jarnsen Kestrow "
    "Lindmarch Mossgrave Norrel Oakhurst Pemberlow Quistgard Ravensby Stroud Thornquist Umberly Vasko "
    "Wexcombe Yarrowin Zellweir Ashdown Birchall Coldwater Drayven Eskerby Fennimore Greyling Harrowgate "
    "Inglemoor Jutland Kettering Larkspur Merrow Netherby Ormsby Pryderi Quarles Redfern Silverton Tresco "
    "Underhay Vintner Wolde Yewdale Zorin"
).split()
TOPICS = {
    "general": "office move,all-hands agenda,travel policy,team survey,holiday calendar,desk booking",
    "payments": "refund queue,card settlement,payout schedule,invoice matching,chargeback process",
    "growth_100%": "referral programme,trial conversion,pricing page,win-back campaign,signup funnel",
    "partner-integration": "partner sandbox,webhook contract,shared test plan,joint launch,exit checklist",
    "hiring": "interview panel,offer approval,salary bands,relocation package,graduate programme",
    "incident_review": "login outage,message backlog,failed failover,expired certificate,runaway retry loop",
    "platform": "build cluster,service mesh,storage tier,release train,capacity plan,node upgrade",
    "data_sync": "nightly export,schema change,replication lag,warehouse load,field mapping",
    "security": "access audit,key rotation,vendor assessment,penetration test,device policy,secret scanning",
    "support": "ticket triage,help centre,escalation path,weekend rota,customer callback,response targets",
    "mobile": "offline mode,push messages,store listing,crash reports,startup time,tablet layout",
    "search": "ranking change,synonym list,index rebuild,result previews,query logging,empty results page",
    "legal": "supplier contract,retention policy,licence renewal,data processing terms,trademark filing",
    "finance": "budget forecast,expense audit,revenue model,tax filing,procurement plan,cost allocation",
    "design": "colour palette,navigation menu,onboarding tour,icon set,accessibility pass,settings page",
    "analytics": "usage dashboard,event taxonomy,cohort report,attribution model,sampling rules",
}
TOPIC_SUBJECTS = {name: subjects.split(",") for name, subjects in TOPICS.items()}
SCOPES = [
    f"{where} {what}"
    for where in ("the northern", "the southern", "the coastal", "the central", "the overseas", "the retail")
    for what in ("region", "pilot", "rollout", "accounts", "office", "programme", "launch")
]
FACT_LABELS = {
    "money": ["approved budget", "revenue target", "cost ceiling", "expected saving", "contract value"],
    "count": ["rollout target", "capacity limit", "expected volume", "backlog size", "migration total"],
    "percent": ["discount ceiling", "error allowance", "expected churn", "adoption goal", "margin floor"],
    "codename": ["internal codename", "project codename", "launch codename", "working codename"],
}
CURRENCIES = ["euros", "dollars", "pounds", "francs"]
UNITS = ["accounts", "requests", "invoices", "sessions", "messages", "records"]
CODE_WORDS = [words.split() for words in (
    "Amber Cobalt Crimson Dapple Ebony Frosted Gilded Hollow Ivory Jade Lilac Maroon Ochre Pewter Russet",
    "Badger Cormorant Dormouse Egret Falcon Gannet Heron Ibex Jackdaw Kestrel Lynx Marten Otter Plover Stoat",
    "Anchor Beacon Causeway Delta Estuary Foundry Gate Harbour Island Junction Lagoon Meadow Orchard Quarry",
)]
TITLES = [
    "{subject} plan for {scope} ({n})",
    "Next steps on the {subject} in {scope} ({n})",
    "Open question about the {subject}, {scope} ({n})",
    "Review of the {subject} for {scope} ({n})",
    "Decide the {subject} approach in {scope} ({n})",
    "Problems with the {subject} in {scope} ({n})",
]
OPENERS = [
    "Here is where we are with the {subject}.",
    "Notes from today's call about the {subject}.",
    "Quick update on the {subject} for the wider group.",
    "I went through the {subject} again this morning.",
    "Following up on the {subject} as promised.",
    "This covers the open points on the {subject}.",
]
FACT_SENTENCES = [
    "The {label} for the {subject} in {scope} is {fact}.",
    "We settled on {fact} as the {label} for the {subject} in {scope}.",
    "After the review, {fact} is the {label} for the {subject} in {scope}.",
    "Everyone agreed that the {label} for the {subject} in {scope} should be {fact}.",
]
QUESTIONS = [
    "What is the {label} for the {subject} in {scope}?",
    "Which {label} was agreed for the {subject} in {scope}?",
    "Does anyone know the {label} for the {subject} in {scope}?",
]
RARE_SENTENCES = [
    "In the files this is listed under {rare}.",
    "Search for {rare} to find the working notes.",
    "The folder is called {rare} for now.",
    "We use {rare} as the label on the board.",
]
FILLERS = [
    "{who} will check the {subject} {when}.",
    "The main concern is {worry}, so {who_low} asked for more time.",
    "Please raise {worry} with the owners {when}.",
    "{who} compared two options and prefers the simpler one because of {worry}.",
    "We can revisit the {subject} {when} if {worry} becomes a problem.",
    "Nothing changes for customers until {who_low} has signed off.",
    "{who} wrote down the steps and will walk through them {when}.",
    "The last attempt at the {subject} stalled because of {worry}.",
    "There is a short checklist, and {who_low} keeps it up to date.",
    "If the {subject} slips, we tell the affected teams {when}.",
]
WHO = [
    "The delivery team", "The on-call engineer", "The finance partner", "The product lead",
    "The regional manager",
    "The operations group", "The review board", "The account team", "The new starter", "The project office",
]  # fmt: skip
WHEN = [
    "before the end of the week", "after the next review", "early next month", "on Thursday afternoon",
    "once testing is finished", "at the quarterly meeting", "during the handover",
    "as soon as the draft is ready",
]  # fmt: skip
WORRIES = [
    "the tight schedule", "missing test coverage", "unclear ownership", "the extra cost", "a late supplier",
    "limited staff cover", "old configuration files", "conflicting feedback", "the manual steps",
    "slow approvals",
]  # fmt: skip
REFERENCES = ["See {key} for the background.", "This depends on {key}.", "Related work is tracked in {key}."]
STATUSES = {
    "issue": ["Backlog", "Todo", "In Progress", "In Review", "Done"],
    "pull_request": ["draft", "open", "approved", "merged"],
}
PRIORITIES = ["low", "medium", "high", "urgent"]


@dataclass(frozen=True)
class _Text:
    title: str
    body: str
    canary: str
    tail_canary: str
    rare: str
    fact: str
    question: str


class _Writer:
    """Writes item text. Every canary, rare word and fact it hands out is used once."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.used: set[str] = set()
        self.questions: set[str] = set()
        self.count = 0

    def write(self, topic: str, subject: str = "", scope: str = "", key: str = "") -> _Text:
        rng = self.rng
        self.count += 1
        kind, label, subject, scope, question = self._ask(topic, subject, scope)
        canary, rare, fact = self.canary(), self.rare(), self.fact(kind)
        words = {"subject": subject, "scope": scope, "label": label, "rare": rare, "fact": fact, "key": key}
        title = rng.choice(TITLES).format(n=self.count, **words)
        title = title[0].upper() + title[1:]
        if rng.random() < 1 / 3:
            title = f"{rare}: {title}"
        parts = [rng.choice(OPENERS), f"Reference {canary}."]
        parts += [rng.choice(FACT_SENTENCES), rng.choice(RARE_SENTENCES)]
        if key:
            parts.append(rng.choice(REFERENCES))
        parts = [p.format(**words) for p in parts] + [self._filler(topic) for _ in range(rng.randint(1, 4))]
        tail = ""
        if self.count % 20 == 7:
            tail = self.canary()
            parts += self._padding(topic, rng.randint(2600, 4000))
            parts.append(f"The closing reference is {tail}.")
        return _Text(title, " ".join(parts), canary, tail, rare, fact, question)

    def rewrite(self, record: Record, at: datetime) -> Record:
        """The same text with every secret replaced by a new one of the same sort."""
        new = {
            "canary": self.canary(),
            "rare": self.rare(),
            "fact": self.fact(_fact_kind(record.fact)),
            "tail_canary": self.canary() if record.tail_canary else "",
        }
        title, body = record.item.title, record.item.body
        for name, value in new.items():
            if value:
                old = getattr(record, name)
                title, body = title.replace(old, value), body.replace(old, value)
        return replace(record, item=replace(record.item, title=title, body=body, updated_at=at), **new)

    def canary(self) -> str:
        return self._unused(lambda: f"cnry{self.rng.getrandbits(32):08x}")

    def rare(self) -> str:
        """Always nine letters with an ending English does not use, so no ordinary word can match."""
        def invent() -> str:
            syllables = [self.rng.choice("bdfgklmnprstvz") + self.rng.choice("aeiou") for _ in range(4)]
            return "".join(syllables) + self.rng.choice("xzv")

        return self._unused(invent)

    def fact(self, kind: str) -> str:
        """Numbers have a fixed width, so one fact is never the end of another."""
        rng = self.rng
        for _ in range(20):
            if kind == "money":
                fact = f"{rng.randint(1000, 9999) / 100:.2f} million {rng.choice(CURRENCIES)}"
            elif kind == "percent":
                fact = f"{rng.randint(1000, 9999) / 100:.2f} percent"
            elif kind == "codename":
                fact = " ".join(rng.choice(words) for words in CODE_WORDS)
            else:
                break
            if fact not in self.used:
                self.used.add(fact)
                return fact
        return self._unused(lambda: f"{rng.randint(100_000, 999_999):,} {rng.choice(UNITS)}")

    def _ask(self, topic: str, subject: str, scope: str) -> tuple[str, str, str, str, str]:
        """Picks what the item is about, with a question nobody asked yet when one is easy to find."""
        rng = self.rng
        for _ in range(8):
            # Only counts have room for millions of different values.
            kind = rng.choice(list(FACT_LABELS)) if self.count < 20_000 else "count"
            about = subject or rng.choice(TOPIC_SUBJECTS[topic])
            where = scope or rng.choice(SCOPES)
            label = rng.choice(FACT_LABELS[kind])
            question = rng.choice(QUESTIONS).format(label=label, subject=about, scope=where)
            if question not in self.questions:
                break
        self.questions.add(question)
        return kind, label, about, where, question

    def _filler(self, topic: str) -> str:
        rng = self.rng
        who = rng.choice(WHO)
        return rng.choice(FILLERS).format(
            who=who, who_low=who[0].lower() + who[1:], when=rng.choice(WHEN), worry=rng.choice(WORRIES),
            subject=rng.choice(TOPIC_SUBJECTS[topic]),
        )  # fmt: skip

    def _padding(self, topic: str, length: int) -> list[str]:
        sentences: list[str] = []
        while length > 0:
            sentences.append(self._filler(topic))
            length -= len(sentences[-1]) + 1
        return sentences

    def _unused(self, invent: Callable[[], str]) -> str:
        value = invent()
        while value in self.used:
            value = invent()
        self.used.add(value)
        return value


def _fact_kind(fact: str) -> str:
    if not fact[0].isdigit():
        return "codename"
    return "percent" if fact.endswith(" percent") else "money" if " million " in fact else "count"


# Who can read what, only as far as choosing references and events needs it

def _team_accounts(world: World, granted: Iterable[str]) -> set[str]:
    """Members of the granted teams and of every team below them."""
    teams = set(granted) & set(world.teams)
    while below := {t.id for t in world.teams.values() if t.parent in teams} - teams:
        teams |= below
    return {member for team in teams for member in world.teams[team].members}


def _place_accounts(world: World, place: Place) -> set[str]:
    found = set(place.people) | (_team_accounts(world, place.teams) if place.teams else set())
    if not place.private:
        found |= {a.id for a in world.accounts.values() if a.source == place.source and a.kind == "member"}
    return found


def _emails(world: World, account_ids: Iterable[str]) -> set[str | None]:
    accounts = (world.accounts[i] for i in account_ids)
    return {a.email for a in accounts if a.active and a.email_verified}


def _reader_emails(world: World, item_id: str) -> set[str | None]:
    record = world.records.get(item_id)
    if record is None:
        return set()
    top = _top(world, record)
    place = world.places.get(top.place)
    if place is None or not place.readers_known:
        return set()
    return _emails(world, _place_accounts(world, place) | top.shared_with)


# The company

@dataclass
class _Person:
    name: str
    email: str
    accounts: dict[str, str]        # source to account id


EVERYWHERE = dict.fromkeys(SOURCES, "member")
EXTRA_PLACES = [
    ("slack", "channel", False), ("linear", "team", True), ("github", "repo", True),
    ("slack", "channel", True),
    ("github", "repo", False), ("linear", "team", False), ("slack", "dm", True), ("github", "repo", True),
]  # fmt: skip
STORY_PLACES = [    # is the Slack, Linear and GitHub place private?
    (False, True, False),       # both ends of a link open, its evidence hidden
    (False, False, False),
    (True, False, True),        # one end hidden
    (False, True, True),
]
PLACE_IDS = {
    "channel": "slack:channel:C", "dm": "slack:channel:D", "team": "linear:team:T", "repo": "github:repo:R",
}  # fmt: skip
ACCOUNT_IDS = {"slack": "slack:user:U", "linear": "linear:user:L", "github": "github:user:"}


class _Company:
    """Builds the first state. Order matters: people, teams, places, then items."""

    def __init__(self, rng: random.Random, size: Size) -> None:
        self.rng, self.size = rng, size
        self.writer = _Writer(rng)
        self.world = World()
        self.links: list[Link] = []
        self.changes: list[Change] = []
        self.identities: dict[str, Identity] = {}
        self.names: set[str] = set()
        self.numbers: dict[str, int] = defaultdict(int)     # last number used per id or key prefix
        self.topics: dict[str, str] = {}                    # place id to topic
        self.weights: dict[str, float] = {}                 # place id to its share of the items
        self.quiet: set[str] = set()                        # places that take no story
        self.tops: dict[str, list[Record]] = defaultdict(list)
        self.authors: dict[str, list[str]] = {}
        self.referable: list[tuple[int, Record]] = []       # story number and an item with a key
        self.place_emails: dict[str, set[str | None]] = {}

        self._add_people()
        self._add_teams()
        self._add_special_places()
        self._add_other_places()
        self._add_items()
        self.world = replace(self.world, links=tuple(self.links), changes=tuple(self.changes))

    # People

    def _add_people(self) -> None:
        owner, twin, other_twin = (self._person() for _ in range(3))
        self._rename(other_twin, twin.name)
        victim, newcomer = self._person(), self._person()
        self.owner, self.victim, self.newcomer = owner, victim, newcomer
        # Same email as someone else: one never verified, one left behind by a person who is gone.
        self.impostor = self._person({"slack": "member"}, email=victim.email, verified=False)
        self.old_accounts = self._person(EVERYWHERE, email=newcomer.email, active=False)
        self.slack_guest = self._person({"slack": "guest"})
        self.linear_guest = self._person({"linear": "guest", "slack": "guest"})
        self.externals = [self._person(dict.fromkeys(SOURCES, "external")) for _ in range(2)]
        self._person(EVERYWHERE, active=False)
        self.members = [owner, twin, other_twin, victim, newcomer]
        while len(self.identities) < self.size.people:
            self._add_ordinary_person(len(self.identities))

    def _add_ordinary_person(self, number: int) -> None:
        if number % 25 == 20:
            self._person({"slack": "guest"})
        elif number % 25 == 21:
            self.externals.append(self._person({"slack": "external", "github": "external"}))
        elif number % 50 == 22:
            self._person(EVERYWHERE, active=False)
        else:
            skipped = {15: "github", 19: "linear", 17: "github"}.get(number % 20)
            self.members.append(self._person({s: "member" for s in SOURCES if s != skipped}))

    def _person(
        self, kinds: dict[str, str] | None = None, email: str = "", verified: bool = True, active: bool = True
    ) -> _Person:
        name = self._new_name()
        email = email or f"{name.lower().replace(' ', '.')}@brindlemark.example"
        person = _Person(name, email, {})
        for source, kind in (kinds or EVERYWHERE).items():
            account_id = self._next_id(ACCOUNT_IDS[source])
            person.accounts[source] = account_id
            self.world.accounts[account_id] = Account(account_id, source, name, email, verified, kind, active)
        if email not in self.identities:
            self.identities[email] = Identity(f"person-{len(self.identities) + 1}", email)
        return person

    def _new_name(self) -> str:
        name = f"{self.rng.choice(FIRST_NAMES)} {self.rng.choice(LAST_NAMES)}"
        while name in self.names:
            name = f"{self.rng.choice(FIRST_NAMES)} {self.rng.choice(LAST_NAMES)}"
        self.names.add(name)
        return name

    def _rename(self, person: _Person, name: str) -> None:
        for account_id in person.accounts.values():
            self.world.accounts[account_id] = replace(self.world.accounts[account_id], name=name)

    def _next_id(self, prefix: str) -> str:
        self.numbers[prefix] += 1
        return f"{prefix}{self.numbers[prefix]}"

    def _some(self, source: str, low: int, high: int) -> set[str]:
        """Account ids of a few members, never the two people whose email someone else also holds."""
        pool = [p.accounts[source] for p in self.members if source in p.accounts]
        pool = [a for a in pool if a not in (self.victim.accounts[source], self.newcomer.accounts[source])]
        return set(self.rng.sample(pool, min(len(pool), self.rng.randint(low, high))))

    # Teams

    def _add_teams(self) -> None:
        git = [p.accounts["github"] for p in self.members if "github" in p.accounts]
        more = [self._some("github", 0, len(git) // 8) for _ in range(6)]
        self.engineering = self._team("engineering", {git[1]} | more[0])
        platform = self._team("platform", {git[2], git[3]} | more[1], self.engineering)
        self._team("platform-storage", {git[5], git[6], self.old_accounts.accounts["github"]}, platform)
        self.release = self._team("release", {git[7]} | more[3])
        tooling = self._team("tooling", {git[4], git[8]} | more[4], self.release)
        self.world.teams[self.release] = replace(self.world.teams[self.release], parent=tooling)
        self.payments = self._team("payments", {git[1], git[2], git[6]} | more[5])
        special = len(self.world.teams)
        others: list[str] = []
        topics = list(TOPICS)
        for number in range(self.size.teams - special):
            parent = self.rng.choice(others) if others and self.rng.random() < 0.4 else None
            name = f"{topics[(number + 6) % len(topics)]}-crew-{number + 1}"
            others.append(self._team(name, self._some("github", 2, 8), parent))
        self.other_teams = others or [self.payments]

    def _team(self, name: str, members: set[str], parent: str | None = None) -> str:
        team_id = self._next_id("github:team:")
        self.world.teams[team_id] = Team(team_id, "github", name, frozenset(members), parent)
        return team_id

    # Places

    def _add_special_places(self) -> None:
        owner, old, guest = self.owner.accounts, self.old_accounts.accounts, self.linear_guest.accounts
        outside = self.externals[:2]
        place = self._place
        place("channel", "general", False, self._some("slack", 3, 6), weight=2)
        place("channel", "payments", False, self._some("slack", 2, 5) | {guest["slack"]})
        shut = {owner["slack"], old["slack"], self.impostor.accounts["slack"]}
        place("channel", "growth_100%", True, self._some("slack", 3, 4) | shut)
        shared = self._some("slack", 2, 4) | {p.accounts["slack"] for p in outside}
        place("channel", "partner-integration", False, shared)
        hiring = self._some("slack", 2, 3) | {owner["slack"], self.slack_guest.accounts["slack"]}
        self.quiet.add(place("channel", "hiring", True, hiring, weight=0.1))
        reviewers = self._some("slack", 3, 5)
        self.quiet.add(place("channel", "incident_review", True, reviewers, weight=0.5, known=False))
        self._direct_message()

        place("team", "payments", False, self._some("linear", 2, 5), weight=1.5)
        team = self._some("linear", 3, 4) | {owner["linear"], guest["linear"], old["linear"]}
        place("team", "platform", True, team, weight=1.5)

        place("repo", "payments", False, set())
        place("repo", "platform", True, {owner["github"]}, {self.engineering})
        place("repo", "data_sync", True, {owner["github"]}, {self.release})
        collaborators = {old["github"], *(p.accounts["github"] for p in outside)}
        place("repo", "partner-integration", True, collaborators, {self.payments})
        place("repo", "search", False, {outside[0].accounts["github"]})

    def _add_other_places(self) -> None:
        topics = list(TOPICS)
        limit = max(4, len(self.members) // 6)
        for number in range(self.size.places - len(self.world.places)):
            source, kind, private = EXTRA_PLACES[number % len(EXTRA_PLACES)]
            if kind == "dm":
                self._direct_message()
                continue
            people = self._some(source, 2, limit) if kind != "repo" or private else set()
            if private and self.rng.random() < 0.8:
                people.add(self.owner.accounts[source])
            if kind != "team" and self.rng.random() < 0.2:
                people.add(self.rng.choice(self.externals).accounts[source])
            teams = set(self.rng.sample(self.other_teams, 1)) if kind == "repo" else set()
            weight = self.rng.lognormvariate(-0.3, 0.7)
            topic = topics[(number * 5 + 8) % len(topics)]
            place_id = self._place(
                kind, topic, private, people, teams, weight, self.rng.random() > 0.02, f"{topic}-{number + 2}"
            )
            if not self.world.places[place_id].readers_known:
                self.quiet.add(place_id)

    def _direct_message(self) -> None:
        people = self._some("slack", 2, 2)
        name = f"dm-{self.numbers[PLACE_IDS['dm']] + 1}"
        self.quiet.add(self._place("dm", self.rng.choice(list(TOPICS)), True, people, weight=0.3, name=name))

    def _place(
        self, kind: str, topic: str, private: bool, people: set[str], teams: Iterable[str] = (),
        weight: float = 1.0, known: bool = True, name: str = "",
    ) -> str:  # fmt: skip
        place_id = self._next_id(PLACE_IDS[kind])
        source = place_id.split(":")[0]
        place = Place(
            place_id, source, kind, name or topic, private, frozenset(people), frozenset(teams), known
        )
        self.world.places[place_id] = place
        self.topics[place_id], self.weights[place_id] = topic, weight
        return place_id

    # Items

    def _add_items(self) -> None:
        for place_id in self.world.places:
            self._add_top(place_id, plain=True)
        self.pools: dict[tuple[str, bool], list[str]] = defaultdict(list)
        for place in self.world.places.values():
            if place.id not in self.quiet:
                self.pools[place.source, place.private].append(place.id)
        for number in range(max(4, self.size.items // 40)):
            self._add_story(number)
        places = list(self.world.places)
        limits = list(accumulate(self.weights[p] for p in places))
        while len(self.world.records) < self.size.items:
            place_id = self.rng.choices(places, cum_weights=limits)[0]
            if self.rng.random() < 0.4:
                self._add_child(self.rng.choice(self.tops[place_id][-8:]))
            else:
                self._add_top(place_id)

    def _add_top(self, place_id: str, plain: bool = False, story: dict[str, str] | None = None) -> Record:
        place = self.world.places[place_id]
        created = START - timedelta(minutes=self.rng.randint(3 * 1440, 120 * 1440))
        shared = frozenset() if plain or place.source != "linear" else self._sharing(place)
        record = self.new_record(place, created, shared=shared, story=story)
        record = self._with_history(record, place)
        self._keep(record)
        self.tops[place_id].append(record)
        return record

    def _add_child(self, parent: Record, story: dict[str, str] | None = None) -> Record:
        created = parent.item.created_at + timedelta(minutes=self.rng.randint(5, 2 * 1440))
        record = self.new_record(self.world.places[parent.place], created, parent, story=story)
        self._keep(record)
        return record

    def _keep(self, record: Record) -> None:
        self.world.records[record.item.id] = record

    def new_record(
        self, place: Place, created: datetime, parent: Record | None = None,
        shared: frozenset[str] = frozenset(), story: dict[str, str] | None = None,
    ) -> Record:  # fmt: skip
        """A new item in the place, not yet part of the company."""
        text = self.writer.write(self.topics[place.id], **(story or {}))
        kind = self._item_kind(place, parent)
        item_id = self._item_id(place, kind)
        container = place.id
        if shared or (parent and _is_shared(parent)):
            container = _issue_container_id(parent.item.id if parent else item_id)
        item = Item(
            item_id, place.source, container, kind, text.title, text.body, created,
            created + timedelta(minutes=self.rng.randint(0, 1440)) if created < START else created,
            author_id=self.rng.choice(self._authors(place)),
            url=f"https://{place.source}.example/item/{item_id}",
            thread_id=parent.item.id if parent else item_id if place.source == "slack" else None,
            status=self.rng.choice(STATUSES[kind]) if kind in STATUSES else None,
            properties=self._properties(place, kind),
        )  # fmt: skip
        return Record(
            item, place.id, parent.item.id if parent else None, shared,
            text.canary, text.tail_canary, text.rare, text.fact, text.question,
        )  # fmt: skip

    def _item_kind(self, place: Place, parent: Record | None) -> str:
        if place.source == "slack":
            return "message"
        if parent:
            return "comment"
        return "issue" if place.source == "linear" or self.rng.random() < 0.3 else "pull_request"

    def _item_id(self, place: Place, kind: str) -> str:
        if place.source == "slack":
            self.numbers["slack"] += 1
            return f"slack:msg:{place.id.split(':')[2]}/{1_760_000_000 + self.numbers['slack']}.000100"
        return self._next_id(f"{place.source}:{kind}:")

    def _authors(self, place: Place) -> list[str]:
        if place.id not in self.authors:
            inside = _place_accounts(self.world, replace(place, private=True))
            everyone = [p.accounts[place.source] for p in self.members if place.source in p.accounts]
            self.authors[place.id] = sorted(inside) or everyone
        return self.authors[place.id]

    def _properties(self, place: Place, kind: str) -> dict[str, object]:
        if kind not in STATUSES:
            return {}
        rng = self.rng
        found: dict[str, object] = {"key": self._key(place), "labels": [self.topics[place.id]]}
        if rng.random() < 0.5:
            found["assignee"] = rng.choice(self._authors(place))
        if place.source == "linear":
            found |= {"priority": rng.choice(PRIORITIES), "due_date": self._due_date()}
            found["project"] = f"{rng.choice(TOPIC_SUBJECTS[self.topics[place.id]])} project"
            if self.numbers[place.id] % 5 == 1:
                found["lead"] = rng.choice(self._authors(place))
        elif place.teams:
            found["code_owners"] = sorted(place.teams)
        return found

    def _key(self, place: Place) -> str:
        """PAY-12 or org/repo#12. The first team of a topic has a bare prefix, the next ones add a number."""
        self.numbers[place.id] += 1
        if place.source == "github":
            return f"brindlemark/{place.name}#{self.numbers[place.id]}"
        prefix = self.topics[place.id][:3].upper()
        if place.name != self.topics[place.id]:
            prefix += f"T{place.id.rsplit('T', 1)[1]}"
        return f"{prefix}-{self.numbers[place.id]}"

    def _due_date(self) -> str:
        return (START + timedelta(days=self.rng.randint(5, 200))).date().isoformat()

    def _sharing(self, place: Place) -> frozenset[str]:
        """Every fifth issue of a private team, and a few in open teams, is shared with someone outside."""
        self.numbers[f"sharing {place.id}"] += 1
        if self.numbers[f"sharing {place.id}"] % (5 if place.private else 15) != 1:
            return frozenset()
        shared = {self.rng.choice(self.externals[:2]).accounts["linear"]}
        if self.rng.random() < 0.5:
            shared |= self._some("linear", 1, 1)
        return frozenset(shared - place.people)

    def _with_history(self, record: Record, place: Place) -> Record:
        """Adds the links to people that the properties state, and the field changes behind them."""
        item = record.item
        for name, rel in (("assignee", "assigned_to"), ("lead", "led_by")):
            if name in item.properties:
                self._link(item.id, rel, item.properties[name], item.id)
        for team in item.properties.get("code_owners", ()):
            self._link(item.id, "code_owned_by", team, item.id)
        if item.kind not in STATUSES:
            return record
        at = item.created_at
        steps = STATUSES[item.kind][: STATUSES[item.kind].index(item.status) + 1]
        edits = [("status", old, new) for old, new in zip(steps, steps[1:], strict=False)]
        if "priority" in item.properties and self.rng.random() < 0.4:
            priority = item.properties["priority"]
            edits.append(("priority", self.rng.choice([p for p in PRIORITIES if p != priority]), priority))
        if "due_date" in item.properties and self.rng.random() < 0.3:
            edits.append(("due_date", None, item.properties["due_date"]))
        for name, old, new in edits:
            at += timedelta(minutes=self.rng.randint(10, 700))
            self.changes.append(Change(item.id, name, old, new, at, self.rng.choice(self._authors(place))))
        return replace(record, item=replace(item, updated_at=max(at, item.updated_at)))

    # Stories

    def _add_story(self, number: int) -> None:
        """A thread, its issue, its pull request and a decision, spread over open and private places."""
        rng = self.rng
        slack, linear, github = (
            rng.choice(self.pools[source, private])
            for source, private in zip(SOURCES, STORY_PLACES[number % len(STORY_PLACES)], strict=True)
        )
        about = {"subject": rng.choice(TOPIC_SUBJECTS[self.topics[linear]]), "scope": rng.choice(SCOPES)}

        def top(place_id: str) -> Record:
            return self._add_top(place_id, story=about | {"key": self._reference(number, place_id)})

        thread, issue, pull = top(slack), top(linear), top(github)
        self._add_child(thread, about)
        reply = self._add_child(thread, about)
        self._add_child(issue, about)
        note = self._add_child(issue, about)
        review = self._add_child(pull, about)
        decision = top(rng.choice(self.pools["slack", number % 3 == 1]))
        self.referable += [(number, r) for r in (issue, pull) if not r.shared_with]

        self._link(thread.item.id, "mentions", issue.item.id, reply.item.id)
        self._link(thread.item.id, "mentions", pull.item.id, thread.item.id, note.item.id)
        self._link(pull.item.id, "closes", issue.item.id, pull.item.id)
        self._link(issue.item.id, "part_of", thread.item.id, issue.item.id)
        self._link(decision.item.id, "supersedes", thread.item.id, decision.item.id)
        self._link(decision.item.id, "mentions", pull.item.id, decision.item.id, review.item.id)

    def _reference(self, story: int, place_id: str) -> str:
        """The key of an item of an earlier story that every reader of this place can open, or nothing.

        Issues shared with someone outside could reach people who cannot, so those get no reference.
        """
        # _sharing counts up when the issue is written; a private team's next issue may be shared.
        place = self.world.places[place_id]
        if place.source == "linear" and self._next_is_shared(place):
            return ""
        here = self._emails_of(place_id)
        found = [r for n, r in self.referable[-30:] if n != story and here <= self._emails_of(r.place)]
        return str(self.rng.choice(found).item.properties["key"]) if found else ""

    def _next_is_shared(self, place: Place) -> bool:
        return (self.numbers[f"sharing {place.id}"] + 1) % (5 if place.private else 15) == 1

    def _emails_of(self, place_id: str) -> set[str | None]:
        if place_id not in self.place_emails:
            accounts = _place_accounts(self.world, self.world.places[place_id])
            self.place_emails[place_id] = _emails(self.world, accounts)
        return self.place_emails[place_id]

    def _link(self, src: str, rel: str, dst: str, *evidence: str) -> None:
        self.links.append(Link(src, rel, dst, "recorded", evidence))


# Events

@dataclass(frozen=True)
class _Proposal:
    """A possible event, and an item whose readers it should change."""
    witness: str
    puts: tuple[Entry, ...] = ()
    deletes: tuple[str, ...] = ()

    @property
    def source(self) -> str:
        return self.witness.split(":")[0]


@dataclass
class _Step:
    """The company at one moment, with lookups for choosing the next event."""
    company: _Company
    world: World
    at: datetime
    tops: dict[str, str] = field(init=False)        # place id to an unshared top item in it
    commented: set[str | None] = field(init=False)

    def __post_init__(self) -> None:
        self.tops = {r.place: i for i, r in self.world.records.items() if not r.parent and not r.shared_with}
        self.commented = {r.parent for r in self.world.records.values()}

    def shuffled[T](self, values: Iterable[T]) -> list[T]:
        found = list(values)
        self.company.rng.shuffle(found)
        return found

    def places(self, kind: str | None = None, private: bool | None = None, known: bool = True) -> list[Place]:
        return self.shuffled(
            p for p in self.world.places.values()
            if p.id in self.tops and p.readers_known == known
            and kind in (None, p.kind) and private in (None, p.private)
        )  # fmt: skip

    def live(self, account_ids: Iterable[str]) -> list[Account]:
        accounts = [self.world.accounts[i] for i in sorted(account_ids)]
        return self.shuffled(a for a in accounts if a.active and a.email_verified)

    def live_members(self, source: str) -> list[Account]:
        accounts = self.world.accounts.values()
        return self.live(a.id for a in accounts if a.source == source and a.kind == "member")

    def issues(self, private: bool, shared: bool = False) -> list[Record]:
        """Linear issues in teams of one sort, those with comments first."""
        teams = {p.id for p in self.places("team", private)}
        found = self.shuffled(
            r for r in self.world.records.values()
            if r.place in teams and not r.parent and bool(r.shared_with) == shared
        )  # fmt: skip
        return sorted(found, key=lambda r: r.item.id not in self.commented)


def _leave(kind: str, step: _Step) -> Iterator[_Proposal]:
    for place in step.places(kind, private=True):
        for account in step.live(place.people):
            yield _Proposal(step.tops[place.id], (replace(place, people=place.people - {account.id}),))


def _join(kind: str, step: _Step) -> Iterator[_Proposal]:
    for place in step.places(kind, private=True):
        for account in step.live_members(place.source):
            if account.id not in place.people:
                yield _Proposal(step.tops[place.id], (replace(place, people=place.people | {account.id}),))


def _collaborator_removed(step: _Step) -> Iterator[_Proposal]:
    for place in step.places("repo", private=True):
        for account in step.live(place.people):
            if account.kind == "external":
                yield _Proposal(step.tops[place.id], (replace(place, people=place.people - {account.id}),))


def _nested_teams(step: _Step) -> Iterator[tuple[Place, Team]]:
    """Private repositories with each team that reaches them only through a granted team above it."""
    teams = step.world.teams
    for place in step.places("repo", private=True):
        reach = set(place.teams)
        while below := {t.id for t in teams.values() if t.parent in reach} - reach:
            reach |= below
        for team_id in step.shuffled(sorted(reach - place.teams)):
            yield place, teams[team_id]


def _github_team_leave(step: _Step) -> Iterator[_Proposal]:
    for place, team in _nested_teams(step):
        for account in step.live(team.members):
            yield _Proposal(step.tops[place.id], (replace(team, members=team.members - {account.id}),))


def _github_team_unparented(step: _Step) -> Iterator[_Proposal]:
    for place, team in _nested_teams(step):
        yield _Proposal(step.tops[place.id], (replace(team, parent=None),))


def _repo_team_removed(step: _Step) -> Iterator[_Proposal]:
    for place in step.places("repo", private=True):
        for team in step.shuffled(sorted(place.teams)):
            yield _Proposal(step.tops[place.id], (replace(place, teams=place.teams - {team}),))


def _flip_privacy(private: bool, step: _Step) -> Iterator[_Proposal]:
    for place in step.places(private=not private):
        if place.kind != "dm":
            yield _Proposal(step.tops[place.id], (replace(place, private=private),))


def _flip_known(known: bool, step: _Step) -> Iterator[_Proposal]:
    for place in step.places(known=not known):
        yield _Proposal(step.tops[place.id], (replace(place, readers_known=known),))


def _issue_shared(step: _Step) -> Iterator[_Proposal]:
    linear = [a.id for a in step.world.accounts.values() if a.source == "linear"]
    for issue in step.issues(private=True):
        outside = step.live(set(linear) - step.world.places[issue.place].people)
        for account in sorted(outside, key=lambda a: a.kind == "member")[:1]:
            yield _Proposal(issue.item.id, (replace(issue, shared_with=frozenset({account.id})),))


def _issue_unshared(step: _Step) -> Iterator[_Proposal]:
    for issue in step.issues(private=True, shared=True):
        yield _Proposal(issue.item.id, (replace(issue, shared_with=frozenset()),))


def _issue_moved(step: _Step) -> Iterator[_Proposal]:
    for issue in step.issues(private=False):
        for place in step.places("team", private=True)[:1]:
            moved = replace(issue, place=place.id, item=replace(issue.item, updated_at=step.at))
            yield _Proposal(issue.item.id, (moved,))


def _item_edited(step: _Step) -> Iterator[_Proposal]:
    for place in step.places(private=True):
        record = step.world.records[step.tops[place.id]]
        yield _Proposal(record.item.id, (step.company.writer.rewrite(record, step.at),))


def _item_created(step: _Step) -> Iterator[_Proposal]:
    for place in step.places(private=True):
        record = step.company.new_record(place, step.at)
        yield _Proposal(record.item.id, (record,))


def _item_deleted(step: _Step) -> Iterator[_Proposal]:
    known = {p.id for p in step.places()}
    found = step.shuffled(r for r in step.world.records.values() if r.place in known and not r.parent)
    for record in sorted(found, key=lambda r: r.item.id not in step.commented):
        yield _Proposal(record.item.id, deletes=(record.item.id,))


def _place_deleted(step: _Step) -> Iterator[_Proposal]:
    for place in step.places():
        yield _Proposal(step.tops[place.id], deletes=(place.id,))


def _account_deactivated(step: _Step) -> Iterator[_Proposal]:
    for place in step.places(private=True):
        for account in step.live(place.people):
            if account.kind == "member":
                yield _Proposal(step.tops[place.id], (replace(account, active=False),))


def _guest_demotion(step: _Step) -> Iterator[_Proposal]:
    for place in step.places("channel", private=False):
        for account in step.live_members("slack"):
            yield _Proposal(step.tops[place.id], (replace(account, kind="guest"),))


EVENT_KINDS: dict[str, Callable[[_Step], Iterator[_Proposal]]] = {
    "channel_leave": partial(_leave, "channel"),
    "channel_join": partial(_join, "channel"),
    "linear_team_leave": partial(_leave, "team"),
    "linear_team_join": partial(_join, "team"),
    "collaborator_removed": _collaborator_removed,
    "github_team_leave": _github_team_leave,
    "github_team_unparented": _github_team_unparented,
    "repo_team_removed": _repo_team_removed,
    "place_made_private": partial(_flip_privacy, True),
    "place_opened": partial(_flip_privacy, False),
    "issue_unshared": _issue_unshared,
    "issue_shared": _issue_shared,
    "issue_moved": _issue_moved,
    "item_edited": _item_edited,
    "item_created": _item_created,
    "item_deleted": _item_deleted,
    "place_deleted": _place_deleted,
    "account_deactivated": _account_deactivated,
    "guest_demotion": _guest_demotion,
    "readers_unknown": partial(_flip_known, False),
    "readers_known": partial(_flip_known, True),
}
# Every kind once, in rounds, so that no event uses up what a later kind needs.
ROUNDS = [
    ["channel_leave", "channel_join", "linear_team_leave", "linear_team_join", "collaborator_removed",
     "github_team_leave", "issue_unshared", "issue_shared", "issue_moved", "item_edited", "item_created",
     "readers_known"],
    ["github_team_unparented", "guest_demotion"],
    ["repo_team_removed", "place_made_private", "account_deactivated", "place_opened", "readers_unknown"],
    ["item_deleted"],
    ["place_deleted"],
]  # fmt: skip


def _write_events(company: _Company, count: int) -> list[Event]:
    rng, world, at = company.rng, company.world, START
    events: list[Event] = []

    def add(kind: str) -> bool:
        nonlocal world, at
        when = at + timedelta(minutes=rng.randint(7, 90))
        found = _next_event(company, world, len(events) + 1, when, kind)
        if found is None:
            return False
        event, world = found
        events.append(event)
        at = when
        return True

    for kinds in ROUNDS:
        for kind in rng.sample(kinds, len(kinds)):
            if not add(kind):
                raise RuntimeError(f"no {kind} event is possible in this company")
    while len(events) < count:
        add(rng.choice(list(EVENT_KINDS)))
    return events


def _next_event(
    company: _Company, world: World, seq: int, at: datetime, kind: str
) -> tuple[Event, World] | None:
    """The first proposal that changes who can read its witness, and the world after it.

    An edit only needs somebody to read it.
    """
    for proposal in EVENT_KINDS[kind](_Step(company, world, at)):
        before = _reader_emails(world, proposal.witness)
        event = make_event(world, seq, at, proposal.source, kind, proposal.puts, proposal.deletes)
        world_after = advance(world, event)
        after = _reader_emails(world_after, proposal.witness)
        if (before and after) if kind == "item_edited" else before != after:
            return event, world_after
    return None


def generate(seed: int = 0, size: str = "small") -> Org:
    """A company of the given size. The same seed and size always give an equal one."""
    company = _Company(random.Random(seed), SIZES[size])
    events = _write_events(company, EVENT_COUNTS[size])
    batches = load_batches(company.world, START)
    people = tuple(company.identities.values())
    return Org(seed, size, company.world, tuple(batches), tuple(events), people)
