"""Who can read what in a synthetic company, worked out from SPEC.md and the World records alone."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from ..models import Change, Link
from .world import Account, Identity, Place, Record, World


@dataclass(frozen=True)
class _Box:
    """What the product calls a container: a place, or one shared Linear issue inside a place."""
    id: str
    place: Place
    shared_with: frozenset[str] = frozenset()

    @property
    def private(self) -> bool:
        return self.place.private or self.place.kind == "dm"


class AnswerKey:
    """Answers for one World, read once at construction. Anything unknown means no access."""

    def __init__(self, world: World) -> None:
        self._world = world
        self._boxes = {place_id: _Box(place_id, place) for place_id, place in world.places.items()}
        # Box id, then item source, to item ids. Items nobody can read are left out.
        self._items_in: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for item_id, record in world.records.items():
            box = self._find_box(record)
            if box:
                self._boxes[box.id] = box
                self._items_in[box.id][record.item.source].add(item_id)

        self._links: dict[str, list[Link]] = defaultdict(list)
        for link in world.links:
            for end in {link.src, link.dst}:
                self._links[end].append(link)
        self._changes: dict[str, list[Change]] = defaultdict(list)
        for change in world.changes:
            self._changes[change.item_id].append(change)

        self._open_boxes: dict[Identity, frozenset[str]] = {}
        self._readable: dict[Identity, frozenset[str]] = {}

    def accounts(self, identity: Identity) -> frozenset[str]:
        return frozenset(account.id for account in self._accounts(identity))

    def can_read(self, identity: Identity, item_id: str) -> bool:
        return item_id in self.readable(identity)

    def readable(self, identity: Identity) -> frozenset[str]:
        """Ids of all items the identity can read."""
        if identity not in self._readable:
            self._readable[identity] = frozenset().union(*(
                items
                for box_id in self._readable_boxes(identity) if box_id in self._items_in
                for source, items in self._items_in[box_id].items() if _source_allowed(identity, source)))
        return self._readable[identity]

    def can_read_place(self, identity: Identity, place_id: str) -> bool:
        return place_id in self._world.places and place_id in self._readable_boxes(identity)

    def readable_sources(self, identity: Identity) -> frozenset[str]:
        """Sources with at least one container the identity can read, even an empty one."""
        return frozenset(self._boxes[box_id].place.source for box_id in self._readable_boxes(identity))

    def can_see_link(self, identity: Identity, link: Link) -> bool:
        return (
            self._can_see_end(identity, link.src)
            and self._can_see_end(identity, link.dst)
            and bool(link.evidence)
            and all(self.can_read(identity, item_id) for item_id in link.evidence)
        )

    def links(self, identity: Identity, item_id: str) -> tuple[Link, ...]:
        """Visible links that start or end at the item."""
        if not self.can_read(identity, item_id):
            return ()
        return tuple(link for link in self._links.get(item_id, ()) if self.can_see_link(identity, link))

    def changes(self, identity: Identity, item_id: str) -> tuple[Change, ...]:
        if not self.can_read(identity, item_id):
            return ()
        return tuple(self._changes.get(item_id, ()))

    def _accounts(self, identity: Identity) -> list[Account]:
        return [account for account in self._world.accounts.values()
                if account.email == identity.email and account.email_verified and account.active]

    def _find_box(self, record: Record) -> _Box | None:
        """The box of the record's top parent, or None if a parent or the place is missing."""
        top: Record | None = record
        seen: set[str] = set()
        while top and top.parent is not None:
            if top.parent in seen:
                return None
            seen.add(top.parent)
            top = self._world.records.get(top.parent)
        place = self._world.places.get(top.place) if top else None
        if not top or not place:
            return None
        if place.source == "linear" and top.shared_with:
            return _Box(f"linear:issue-access:{top.item.id}", place, top.shared_with)
        return _Box(place.id, place)

    def _readable_boxes(self, identity: Identity) -> frozenset[str]:
        if identity not in self._open_boxes:
            readers = [(account, self._teams_reached(account)) for account in self._accounts(identity)]
            self._open_boxes[identity] = frozenset(
                box.id for box in self._boxes.values()
                if _agent_allowed(identity, box)
                and any(_account_reads(account, teams, box) for account, teams in readers))
        return self._open_boxes[identity]

    def _teams_reached(self, account: Account) -> set[str]:
        """Teams whose grants reach the account: its own teams and every team above them."""
        reached: set[str] = set()
        for own in self._world.teams.values():
            team = own if account.id in own.members else None
            while team and team.id not in reached and team.source == account.source:
                reached.add(team.id)
                team = self._world.teams.get(team.parent) if team.parent is not None else None
        return reached

    def _can_see_end(self, identity: Identity, end: str) -> bool:
        if end in self._world.records:
            return self.can_read(identity, end)
        return end in self._world.accounts or end in self._world.teams


def _account_reads(account: Account, teams: set[str], box: _Box) -> bool:
    place = box.place
    if account.source != place.source or not place.readers_known:
        return False
    return (
        (account.kind == "member" and not box.private)
        or account.id in place.people
        or account.id in box.shared_with
        or (place.kind == "repo" and not teams.isdisjoint(place.teams))
    )


def _source_allowed(identity: Identity, source: str) -> bool:
    grant_sources = identity.grant.sources if identity.grant else None
    return all(allowed is None or source in allowed for allowed in (grant_sources, identity.session_sources))


def _agent_allowed(identity: Identity, box: _Box) -> bool:
    if not _source_allowed(identity, box.place.source):
        return False
    grant = identity.grant
    return grant is None or not box.private or grant.private or box.id in grant.containers
