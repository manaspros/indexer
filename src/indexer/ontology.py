"""The fixed core of types and relations, and the company terms a person has approved.

Terms come from a reviewed JSON file. The program can suggest terms, but a term does nothing until the
file names who approved it and when.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import Item, Link, Scope
from .ports import Store

ONTOLOGY_VERSION = "0.1"

# What each type means, and the Item.kind values that fill it. Nothing here is guessed from text.
ENTITY_TYPES: dict[str, tuple[str, frozenset[str]]] = {
    "WorkItem": ("An issue or ticket.", frozenset({"issue"})),
    "Project": ("A planned piece of work that groups work items.", frozenset({"project"})),
    "CodeChange": ("A pull request or commit.", frozenset({"pull_request", "commit"})),
    "Conversation": ("A chat message or comment, read with its thread.", frozenset({"message", "comment"})),
    "Document": ("A written document.", frozenset({"document"})),
    "Person": ("An account of a person or group in a source tool.", frozenset()),
}


@dataclass(frozen=True)
class Relation:
    meaning: str
    src: frozenset[str]
    dst: frozenset[str]


_ITEMS = frozenset(ENTITY_TYPES) - {"Person"}
_PERSON = frozenset({"Person"})
_WORK = frozenset({"WorkItem", "Project", "CodeChange"})

# There is no "owned_by": assignee, lead, code owner and claimed owner are different facts.
RELATIONS: dict[str, Relation] = {
    "mentions": Relation("The first item refers to the second.", _ITEMS, _ITEMS),
    "closes": Relation("Finishing the first closes the second.", frozenset({"CodeChange"}), _WORK),
    "part_of": Relation("The first belongs to the second.", _ITEMS, _ITEMS),
    "blocks": Relation("The second cannot finish before the first.", _WORK, _WORK),
    "duplicates": Relation("The first repeats the second.", _WORK, _WORK),
    "supersedes": Relation("The first replaces the second.", _ITEMS, _ITEMS),
    "assigned_to": Relation("The person the source tool records as doing the work.", _WORK, _PERSON),
    "leads": Relation("The person the source tool records as project lead.", _PERSON, _WORK),
}


def entity_type(item: Item) -> str | None:
    return next((name for name, (_, kinds) in ENTITY_TYPES.items() if item.kind in kinds), None)


def link_fits(link: Link, src_type: str | None, dst_type: str | None) -> bool:
    """Whether the core allows this relation between these types. Unknown relations and types do not fit."""
    relation = RELATIONS.get(link.rel)
    return relation is not None and src_type in relation.src and dst_type in relation.dst


class TermError(ValueError):
    """The reviewed file is wrong. Loading stops, so a mistake never widens an audience."""


@dataclass(frozen=True)
class Term:
    name: str
    definition: str
    # Container ids. A caller must be able to read all of them. None means every caller, guests included.
    # An empty set means nobody.
    audience: frozenset[str] | None
    aliases: tuple[str, ...] = ()
    linked_items: tuple[str, ...] = ()
    approved_by: str | None = None
    approved_at: datetime | None = None

    @property
    def approved(self) -> bool:
        return bool(self.approved_by) and self.approved_at is not None

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


def _in_audience(term: Term, scope: Scope) -> bool:
    if not term.approved or not scope.containers:
        return False
    if term.audience is None:
        return True
    return bool(term.audience) and term.audience <= scope.containers


class Glossary:
    """Approved terms. Every read takes a Scope; unapproved terms are only reachable through `pending`."""

    def __init__(self, terms: Iterable[Term] = ()) -> None:
        terms = tuple(terms)
        self._terms = tuple(t for t in terms if t.approved)
        self.pending = tuple(t for t in terms if not t.approved)    # for the reviewer, never for a caller

    def visible(self, scope: Scope, store: Store) -> list[Term]:
        """Terms this caller may see, without the linked items they cannot read."""
        terms = [t for t in self._terms if _in_audience(t, scope)]
        readable = store.items(scope, [i for t in terms for i in t.linked_items])
        return [replace(t, linked_items=tuple(i for i in t.linked_items if i in readable)) for t in terms]

    def lookup(self, scope: Scope, store: Store, name: str) -> list[Term]:
        """Terms with this exact name or alias, ignoring case. Two terms can share an alias."""
        wanted = name.strip().casefold()
        return [t for t in self.visible(scope, store) if wanted in {n.casefold() for n in t.names}]

    def expand(self, scope: Scope, query: str) -> list[str]:
        """Other names for the terms in a query, for the search pipeline to add."""
        found: dict[str, str] = {}
        for term in self._terms:
            if _in_audience(term, scope) and any(_contains(query, n) for n in term.names):
                for other in term.names:
                    if not _contains(query, other):
                        found.setdefault(other.casefold(), other)
        return list(found.values())


def _contains(text: str, name: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.IGNORECASE) is not None


def load_terms(path: Path) -> Glossary:
    """Read the reviewed file: {"terms": [{name, definition, audience, aliases, linked_items,
    approved_by, approved_at}]}. `audience` is "everyone" or a list of container ids."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise TermError(f"{path}: not valid JSON: {error}") from error
    entries = data.get("terms") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise TermError(f'{path}: expected {{"terms": [...]}}')
    terms = [_parse_term(entry, f"{path}: term {n}") for n, entry in enumerate(entries, 1)]
    seen: set[tuple[str, frozenset[str] | None]] = set()
    for term in terms:
        key = (term.name.casefold(), term.audience)
        if key in seen:
            raise TermError(f"{path}: {term.name!r} is defined twice for the same audience")
        seen.add(key)
    return Glossary(terms)


_FIELDS = {"name", "definition", "audience", "aliases", "linked_items", "approved_by", "approved_at"}


def _parse_term(entry: Any, where: str) -> Term:
    if not isinstance(entry, dict):
        raise TermError(f"{where}: expected an object")
    if unknown := set(entry) - _FIELDS:
        raise TermError(f"{where}: unknown fields {sorted(unknown)}")
    approved_by, approved_at = entry.get("approved_by"), entry.get("approved_at")
    if (approved_by is None) != (approved_at is None):
        raise TermError(f"{where}: approved_by and approved_at must be given together")
    return Term(
        name=_text(entry, "name", where),
        definition=_text(entry, "definition", where),
        audience=_audience(entry.get("audience"), where),
        aliases=_strings(entry.get("aliases", []), "aliases", where),
        linked_items=_strings(entry.get("linked_items", []), "linked_items", where),
        approved_by=None if approved_by is None else _text(entry, "approved_by", where),
        approved_at=None if approved_at is None else _when(approved_at, where),
    )


def _text(entry: Mapping[str, Any], field: str, where: str) -> str:
    value = entry.get(field)
    if not isinstance(value, str) or not value.strip():
        raise TermError(f"{where}: {field} must be text")
    return value.strip()


def _strings(value: Any, field: str, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise TermError(f"{where}: {field} must be a list of text")
    return tuple(v.strip() for v in value)


def _audience(value: Any, where: str) -> frozenset[str] | None:
    if value == "everyone":
        return None
    containers = frozenset(_strings(value, "audience", where))
    if not containers:
        raise TermError(f'{where}: audience must be "everyone" or at least one container id')
    return containers


def _when(value: Any, where: str) -> datetime:
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise TermError(f"{where}: approved_at must be an ISO date and time") from error
    if when.tzinfo is None:
        raise TermError(f"{where}: approved_at needs a time zone")
    return when


# "Payment Service Provider (PSP)": the capitals must match the words before them.
_ACRONYM = re.compile(r"\b((?:[A-Z][\w-]*[ ]){1,6}[A-Z][\w-]*) \(([A-Z]{2,7})\)")


def suggest_terms(items: Iterable[Item]) -> list[Term]:
    """Unapproved drafts from acronyms spelled out in text. The audience is every container they came from."""
    found: dict[tuple[str, str], list[Item]] = {}
    for item in items:
        for phrase, acronym in _ACRONYM.findall(f"{item.title}\n{item.body}"):
            words = phrase.split()[-len(acronym):]
            if "".join(w[0] for w in words) == acronym:
                found.setdefault((" ".join(words), acronym), []).append(item)
    return [
        Term(name=name, definition=f"{acronym} stands for {name}.", aliases=(acronym,),
             audience=frozenset(i.container_id for i in sources),
             linked_items=tuple(dict.fromkeys(i.id for i in sources)))
        for (name, acronym), sources in found.items()
    ]


def terms_json(terms: Sequence[Term]) -> str:
    """Terms in the reviewed file's format, for a person to edit and approve."""
    return json.dumps({"terms": [term_facts(t) for t in terms]}, indent=2, ensure_ascii=False) + "\n"


def term_facts(term: Term) -> dict[str, Any]:
    """Every fact in a term, as structured data. `term_text` holds exactly the same facts as prose."""
    return {
        "name": term.name,
        "aliases": list(term.aliases),
        "definition": term.definition,
        "linked_items": list(term.linked_items),
        "audience": "everyone" if term.audience is None else sorted(term.audience),
        "approved_by": term.approved_by,
        "approved_at": term.approved_at.isoformat() if term.approved_at else None,
    }


def term_text(term: Term) -> str:
    facts = term_facts(term)
    audience = facts["audience"]
    lines = [f"{term.name}: {term.definition}"]
    if term.aliases:
        lines.append(f"Also called: {', '.join(term.aliases)}.")
    if term.linked_items:
        lines.append(f"Related items: {', '.join(term.linked_items)}.")
    lines.append(f"Audience: {audience if isinstance(audience, str) else ', '.join(audience)}.")
    if term.approved:
        lines.append(f"Approved by {term.approved_by} at {facts['approved_at']}.")
    return "\n".join(lines)


def core_facts() -> dict[str, dict[str, str]]:
    return {"types": {name: meaning for name, (meaning, _) in ENTITY_TYPES.items()},
            "relations": {name: relation.meaning for name, relation in RELATIONS.items()}}


def plain_text(glossary: Glossary, scope: Scope, store: Store) -> str:
    """The control arm: the core's definitions and this caller's approved terms, without any structure."""
    core = [f"{name}: {meaning}" for group in core_facts().values() for name, meaning in group.items()]
    return "\n\n".join(["\n".join(core), *(term_text(t) for t in glossary.visible(scope, store))]) + "\n"
