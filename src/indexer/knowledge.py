"""Links from text, and what the sources record about one item: its current state and its history.

Everything read here goes through a Scope. Hidden and missing look the same: None, or simply absent.
Disagreements are returned as conflicts for the reader to weigh; nothing here picks a winner.
"""
from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, NamedTuple

from .claims import Claim, visible_claims
from .models import Change, Item, Link, Ref, Scope
from .ontology import Glossary, entity_type
from .ports import Store

# References in text

_URL = re.compile(r"https?://[^\s<>|\"')\]]+")
_GITHUB_URL = re.compile(r"https?://[^/\s]+/([\w.-]+/[\w.-]+)/(?:pull|issues)/(\d+)(?![\w-])")
_LINEAR_URL = re.compile(r"https?://linear\.app/[^/\s]+/issue/([A-Za-z][A-Za-z0-9]*-\d+)(?![\w-])")
_SLACK_URL = re.compile(r"https?://[\w.-]+\.slack\.com/archives/\w+/p\d+")
_REPO_NUMBER = re.compile(r"(?<![\w/.-])([\w.-]+/[\w.-]+#\d+)\b")
_TICKET = re.compile(r"(?<![\w/.-])([A-Z][A-Z0-9]{0,9}-\d{1,7})(?![\w-])")
_NUMBER = re.compile(r"(?<![\w/&#])#(\d+)\b")


class _Marked(NamedTuple):
    text: str                       # each reference replaced by "\0<n>\0"
    keys: list[tuple[str, ...]]     # the keys each reference may be stored under


def _mark(text: str, repo: str | None = None, any_case: bool = False) -> _Marked:
    keys: list[tuple[str, ...]] = []

    def put(*found: str) -> str:
        keys.append(found)
        return f"\0{len(keys) - 1}\0"

    def url(match: re.Match[str]) -> str:
        whole = match[0].rstrip(".,;:!?")
        rest = match[0][len(whole):]
        if m := _GITHUB_URL.match(whole):
            return put(f"{m[1]}#{m[2]}") + rest
        if m := _LINEAR_URL.match(whole):
            return put(m[1].upper()) + rest
        if m := _SLACK_URL.match(whole):
            return put(*dict.fromkeys((m[0], whole))) + rest    # replies are stored with their query string
        return " " + rest

    text = _URL.sub(url, html.unescape(text).replace("\0", " "))
    text = _REPO_NUMBER.sub(lambda m: put(m[1]), text)
    ticket = re.compile(_TICKET.pattern, re.IGNORECASE) if any_case else _TICKET
    text = ticket.sub(lambda m: put(m[1]), text)
    if repo:
        text = _NUMBER.sub(lambda m: put(f"{repo}#{m[1]}"), text)
    return _Marked(text, keys)


def text_keys(text: str, any_case: bool = False) -> list[str]:
    """Every key or URL named in a text, in no promised order."""
    return list(dict.fromkeys(k for keys in _mark(text, any_case=any_case).keys for k in keys))


def _mark_item(item: Item) -> _Marked:
    repo, hash_, _ = str(item.properties.get("key") or "").partition("#")
    return _mark(f"{item.title}\n{item.body}", repo if hash_ else None)


_REF = r"\0(\d+)\0"
_SUBJECT = rf"(?:{_REF}|(?:^|\b)this(?: \w+)?|^[\W_]{{0,20}})"
_ACTIVE = re.compile(rf"{_SUBJECT}\s*\b(?:supersedes|replaces)\s+{_REF}", re.IGNORECASE)
_PASSIVE = re.compile(rf"{_SUBJECT}\s*(?:\b(?:is|was|has been)\s+)?(?:now\s+)?"
                      rf"\b(?:superseded|replaced)\s+by\s+{_REF}", re.IGNORECASE)
_UNSURE = re.compile(r"\b(?:not|never|no|if|unless|whether|should|might|may|maybe|could|would|will|"
                     r"once|when|until|think|probably|perhaps|unlike)\b|n['\u2019]t\b", re.IGNORECASE)


class _Replacement(NamedTuple):
    newer: tuple[str, ...] | None   # None: the item that contains the text
    older: tuple[str, ...] | None


def _replacements(item: Item, marked: _Marked) -> list[_Replacement]:
    """Replacements a text states outright. Questions, negations, conditions and quoted lines do not count."""
    found = []
    for sentence in re.findall(r"[^.!?\n]+[.!?]?", marked.text):
        if sentence.endswith("?") or sentence.lstrip().startswith(">") or _UNSURE.search(sentence):
            continue
        sentence = sentence.strip()
        for m in _ACTIVE.finditer(sentence):
            found.append(_Replacement(marked.keys[int(m[1])] if m[1] else None, marked.keys[int(m[2])]))
        for m in _PASSIVE.finditer(sentence):
            # In a message, "superseded by X" is about something else in the conversation. We can't tell what.
            if m[1] or item.kind not in ("message", "comment"):
                found.append(_Replacement(marked.keys[int(m[2])], marked.keys[int(m[1])] if m[1] else None))
    return found


def _own_names(*names: object) -> set[str]:
    """What a text may call its own item. A Slack reply's URL is also written without its thread."""
    found = {str(v).casefold() for v in names if v}
    return found | {m[0] for v in found if (m := _SLACK_URL.match(v))}


def extract_refs(item: Item) -> list[Ref]:
    """The RefExtractor for the store. Pure: a key that matches no item simply never resolves."""
    marked = _mark_item(item)
    superseded = {k for r in _replacements(item, marked) if r.newer is None for k in r.older or ()}
    attached = dict.fromkeys(k for url in item.properties.get("linked_urls") or ()
                             for k in (url, *text_keys(url)))
    own = _own_names(item.properties.get("key"), item.url)
    keys = [k for k in dict.fromkeys([*attached, *(k for keys in marked.keys for k in keys)])
            if k.casefold() not in own]
    return [Ref("supersedes", k) if k in superseded
            else Ref("mentions", k, "recorded" if k in attached else "stated") for k in keys]


def exact_items(store: Store, scope: Scope, query: str) -> list[str]:
    """Readable items a query names outright: an item id, or keys and URLs such as ENG-1423."""
    keys = text_keys(query, any_case=True)
    found = store.find(scope, keys) if keys else {}
    whole = query.strip()
    return list(dict.fromkeys([*store.items(scope, [whole]), *(i for k in keys for i in found.get(k, []))]))


def find_entity(store: Store, scope: Scope, name_or_ref: str, glossary: Glossary | None = None) -> list[Item]:
    """Readable items named by an id, key or URL, or else linked to an approved term with this exact name.

    Several results mean the name is ambiguous. Without a glossary, only ids, keys and URLs resolve.
    """
    ids = exact_items(store, scope, name_or_ref)
    if not ids and glossary:
        ids = [i for term in glossary.lookup(scope, store, name_or_ref) for i in term.linked_items]
    items = store.items(scope, ids)
    return [items[i] for i in dict.fromkeys(ids) if i in items]


# Views of one item

@dataclass(frozen=True)
class Fact:
    value: str
    basis: Literal["recorded", "stated", "claimed"]
    evidence: tuple[str, ...]       # item ids
    since: datetime | None = None   # when the source recorded it, or when it was said. None: not known


@dataclass(frozen=True)
class Related:
    item_id: str
    rel: str
    direction: Literal["out", "in"]     # "out": the viewed item is the first end
    basis: Literal["recorded", "stated", "inferred"]
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class Conflict:
    about: str                      # "owner", "superseded_by", or a field name
    reason: str
    facts: tuple[Fact, ...]


@dataclass(frozen=True)
class EntityView:
    item_id: str
    type: str | None
    title: str
    url: str | None
    updated_at: datetime
    fields: Mapping[str, Fact]
    # Four different facts. They are never merged into one owner.
    assignees: tuple[Fact, ...]
    leads: tuple[Fact, ...]
    code_owners: tuple[Fact, ...]
    claimed_owners: tuple[Fact, ...]
    links: tuple[Related, ...]
    superseded_by: tuple[Fact, ...]
    claims: tuple[Claim, ...]
    conflicts: tuple[Conflict, ...]
    evidence_ids: tuple[str, ...]   # everything this view rests on; recheck these before returning it


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: Literal["created", "change", "discussion"]
    item_id: str
    actor_id: str | None = None
    field: str | None = None
    old: str | None = None
    new: str | None = None
    text: str | None = None


@dataclass(frozen=True)
class HistoryView:
    item_id: str
    events: tuple[Event, ...]       # oldest first
    truncated: bool                 # older readable events were left out
    superseded_by: tuple[Fact, ...]
    evidence_ids: tuple[str, ...]


@dataclass
class _Context:
    """One item with its readable surroundings, loaded once for either view."""
    store: Store
    scope: Scope
    item: Item
    links: list[Link] = field(default_factory=list)         # to other items
    people: list[Link] = field(default_factory=list)        # to principals
    near: dict[str, Item] = field(default_factory=dict)     # readable items at the other end or in evidence


_PEOPLE = {"assigned_to": "assignee", "led_by": "lead", "code_owned_by": "code_owners"}
_FIELDS = ("status", "due_date", "priority", "labels", "project")


def _load(store: Store, scope: Scope, item_id: str) -> _Context | None:
    item = store.items(scope, [item_id]).get(item_id)
    if item is None:
        return None
    context = _Context(store, scope, item)
    links = store.links(scope, item_id)
    context.near = store.items(scope, list({i for k in links for i in (k.src, k.dst, *k.evidence)}))
    for link in links:
        # The store checks this too. A link is never shown on one check alone.
        if not link.evidence or not all(e in context.near for e in link.evidence):
            continue
        if link.rel in _PEOPLE:
            if link.src == item_id:
                context.people.append(link)
        elif link.src in context.near and link.dst in context.near:
            context.links.append(link)
    return context


def current_state(store: Store, scope: Scope, item_id: str,
                  claims: Iterable[Claim] = ()) -> EntityView | None:
    """What the sources record about an item now. None if it is missing or hidden."""
    context = _load(store, scope, item_id)
    if context is None:
        return None
    item, changes = context.item, store.changes(scope, item_id)
    show = _shown_values(context, changes)

    def recorded(name: str, value: object) -> Fact:
        text = ", ".join(map(str, value)) if isinstance(value, list | tuple) else str(value)
        return Fact(text, "recorded", (item.id,), _since(changes, name, text))

    fields = {}
    for name in _FIELDS:
        value = item.status if name == "status" else item.properties.get(name)
        if value not in (None, "", []) and show(str(value)):
            fields[name] = recorded(name, value)

    roles: dict[str, tuple[Fact, ...]] = {}
    for rel, name in _PEOPLE.items():
        value = item.properties.get(name)
        values = value if isinstance(value, list | tuple) else [value] if value else []
        facts = {str(v): recorded(name, v) for v in values}
        for link in context.people:
            if link.rel == rel and link.basis == "recorded":
                facts.setdefault(link.dst, Fact(link.dst, "recorded", link.evidence,
                                                _since(changes, name, link.dst)))
        roles[name] = tuple(facts.values())

    about = tuple(c for c in visible_claims(store, scope, claims) if _is_about(c, item))
    claimed = tuple(Fact(c.person, "claimed", tuple(c.inputs), c.said_at)
                    for c in about if c.kind == "ownership" and c.person)
    superseded = _superseded_by(context)
    conflicts = [
        *_history_conflicts(item, changes, fields.get("status"), roles),
        *_owner_conflicts(store, roles["assignee"] + roles["lead"], claimed),
        *_replacement_conflicts(context, superseded),
    ]
    related = tuple(
        Related(k.dst if k.src == item.id else k.src, k.rel, "out" if k.src == item.id else "in",
                k.basis, k.evidence)
        for k in context.links)
    facts = [f for group in (*roles.values(), claimed, superseded) for f in group]
    evidence = [item.id, *(e for f in facts for e in f.evidence),
                *(i for r in related for i in (r.item_id, *r.evidence)), *(f.value for f in superseded),
                *(i for c in about for i in c.inputs)]
    return EntityView(
        item_id=item.id, type=entity_type(item), title=item.title, url=item.url, updated_at=item.updated_at,
        fields=fields, assignees=roles["assignee"], leads=roles["lead"], code_owners=roles["code_owners"],
        claimed_owners=claimed, links=related, superseded_by=superseded, claims=about,
        conflicts=tuple(conflicts), evidence_ids=tuple(dict.fromkeys(evidence)))


def history(store: Store, scope: Scope, item_id: str, limit: int = 200) -> HistoryView | None:
    """Recorded changes and the readable discussion linked to an item. None if it is missing or hidden."""
    context = _load(store, scope, item_id)
    if context is None:
        return None
    item, changes = context.item, store.changes(scope, item_id)
    show = _shown_values(context, changes)
    events = [Event(item.created_at, "created", item.id, item.author_id)]
    for c in changes:
        if show(c.old) and show(c.new):
            events.append(Event(c.at, "change", item.id, c.actor_id, c.field, c.old, c.new))

    talk = {k.src for k in context.links} | {k.dst for k in context.links}
    linked = [context.near[i] for i in talk if context.near[i].kind in ("message", "comment")]
    threads = {item.thread_id or item.id, *(i.thread_id or i.id for i in linked)}
    said = {i.id: i for i in linked}
    for thread in sorted(threads):
        said.update((i.id, i) for i in store.thread(scope, thread))
    said.pop(item.id, None)
    events += [Event(i.created_at, "discussion", i.id, i.author_id, text=i.body) for i in said.values()]

    events.sort(key=lambda e: (e.at, e.kind != "created", e.item_id))
    kept = events[max(0, len(events) - limit):]
    superseded = _superseded_by(context)
    evidence = [item.id, *(e.item_id for e in kept), *(i for f in superseded for i in (f.value, *f.evidence))]
    return HistoryView(item.id, tuple(kept), len(kept) < len(events), superseded,
                       tuple(dict.fromkeys(evidence)))


def _shown_values(context: _Context, changes: Iterable[Change]) -> Callable[[str | None], bool]:
    """Whether a field value may be shown. One that is an item id is a link, so that item must be readable."""
    prefix = f"{context.item.source}:"
    values = {str(context.item.properties.get(n)) for n in _FIELDS}
    values |= {v for c in changes if c.field in _FIELDS for v in (c.old, c.new) if v}
    ids = {v for v in values if v.startswith(prefix)}
    hidden = ids - set(context.store.items(context.scope, list(ids)))
    return lambda value: value not in hidden


def _since(changes: Iterable[Change], name: str, value: str) -> datetime | None:
    latest = max((c for c in changes if c.field == name), key=lambda c: c.at, default=None)
    return latest.at if latest and latest.new == value else None


def _is_about(claim: Claim, item: Item) -> bool:
    if claim.subject is None:
        return False
    own = _own_names(item.id, item.url, item.properties.get("key"))
    return any(s.casefold() in own for s in (claim.subject, *text_keys(claim.subject)))


def _superseded_by(context: _Context) -> tuple[Fact, ...]:
    """Newer items, only where a source records the replacement or a readable text states it outright."""
    item = context.item
    found = {}
    for link in context.links:
        if link.rel == "supersedes" and link.dst == item.id and link.basis != "inferred":
            found[link.src] = Fact(link.src, link.basis, link.evidence,
                                   None if link.basis == "recorded" else context.near[link.src].created_at)

    stated = [(text, r) for text in {item.id: item, **context.near}.values()
              for r in _replacements(text, _mark_item(text))]
    keys = {k for _, r in stated for side in r if side for k in side}
    ids = context.store.find(context.scope, sorted(keys)) if keys else {}

    def end(side: tuple[str, ...] | None, text: Item) -> set[str]:
        return {text.id} if side is None else {i for k in side for i in ids.get(k, [])}

    for text, replacement in stated:
        newer, older = end(replacement.newer, text), end(replacement.older, text)
        if older == {item.id} and len(newer) == 1 and newer != older:
            found.setdefault(*newer, Fact(*newer, "stated", (text.id,), text.created_at))
    return tuple(found.values())


def _history_conflicts(item: Item, changes: list[Change], status: Fact | None,
                       roles: Mapping[str, tuple[Fact, ...]]) -> Iterable[Conflict]:
    for name, facts in (("status", (status,) if status else ()), ("assignee", roles["assignee"]),
                        ("lead", roles["lead"])):
        latest = max((c for c in changes if c.field == name), key=lambda c: c.at, default=None)
        if latest and latest.new and facts and latest.new not in {f.value for f in facts}:
            yield Conflict(name, "The current field and the latest recorded change disagree.",
                           (*facts, Fact(latest.new, "recorded", (item.id,), latest.at)))


def _owner_conflicts(store: Store, recorded: tuple[Fact, ...],
                     claimed: tuple[Fact, ...]) -> Iterable[Conflict]:
    def person(fact: Fact) -> str:
        return store.person_of(fact.value) or fact.value

    known = {person(f) for f in recorded}
    others = tuple(f for f in claimed if person(f) not in known)
    if others and (recorded or len({person(f) for f in others}) > 1):
        yield Conflict("owner", "Someone said to own this does not match the others. A name written in text "
                                "is not matched to an account.", (*recorded, *others))


def _replacement_conflicts(context: _Context, superseded: tuple[Fact, ...]) -> Iterable[Conflict]:
    replaced = {k.dst for k in context.links if k.rel == "supersedes" and k.src == context.item.id}
    if len(superseded) > 1:
        yield Conflict("superseded_by", "More than one item is said to replace this one.", superseded)
    elif superseded and superseded[0].value in replaced:
        yield Conflict("superseded_by", "Each item is said to replace the other.", superseded)
