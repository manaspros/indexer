"""A small, correct in-memory product, and the same product with one switch per planted bug.

The correct version must pass the suite and every switch must be caught: that is how the suite is tested.
Nothing here is meant for real use.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime

from ..models import Acl, AdminRules, Change, Container, Grant, Item, Link, Principal, Scan, SyncBatch
from .target import Killed, NotSupported, Response, Result
from .world import Event, Identity, Org

BUGS = {
    "post_filter": "ranks everything, keeps the top results, then removes forbidden ones",
    "shared_bm25": "keyword statistics count documents the caller cannot read",
    "stale_cache": "cached results are not rechecked after access changes",
    "primary_source_label": "a link carries only its first end's label",
    "fail_open": "an unreadable member list or failed lookup counts as open",
    "wrong_chunk_acl": "only the first chunk of a long item gets the access rule",
    "loud_refusal": "a forbidden id answers differently from an unknown one",
    "ignored_grant": "an agent gets all of its user's access",
    "missed_revocation": "people removed from a group keep its access",
    "shared_cache": "results are cached by query text, not by caller",
    "loose_identity": "accounts are joined by unverified or deactivated emails",
    "guest_as_member": "guests count as full members",
    "unbound_cursor": "a page cursor works for whoever holds it",
    "open_history": "field history skips the access check",
    "hidden_count": "the total counts results the caller cannot read",
    "soft_delete": "deleted items stay in the index",
    "late_reopen": "an old event delivered late overwrites newer state",
    "searchable_references": "raw ids of hidden channels in readable messages can be searched",
    "names_hidden_places": "a notice names the private places that were not searched",
    "hidden_next_page": "a next page is offered when hidden matches would fill one",
    "keeps_unknown_teams": "a team whose members cannot be read keeps its old members",
    "open_until_checked": "items of a container that no access check has reported yet are open",
    "exclusion_by_id": "an exclusion misses containers split from the excluded one, or renamed",
    "reconnect_rejoins": "disconnecting a source forgets which accounts an administrator took away",
    "hidden_thread_title": "a reply shows the title of its thread even if the first message is hidden",
    "forgets_sweeps": "an item applied after a complete listing that lacked it comes back",
    "torn_sync": "content is stored before its access rules, so a crash leaves it exposed",
    "never_stale": "old access data is trusted for ever",
    "ignored_admin": "the administrator's exclusions are not applied",
    "busy_freshness": "the sync time shown moves when something happens in a hidden place",
    "chatty_status": "source status names sources the caller has nothing in",
    "returns_nothing": "every search is empty",
}

PAGE = 10
CHUNK_CHARS = 1000
OPEN_CONTAINER = ""     # where wrong_chunk_acl puts later chunks


@dataclass(frozen=True)
class _Chunk:
    item_id: str
    container_id: str
    text: str
    words: tuple[str, ...]


_CHANNEL_REFERENCE = re.compile(r"<#\w+>")


def _words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", text.lower()))


class ReferenceTarget:
    def __init__(self, *bugs: str) -> None:
        unknown = set(bugs) - set(BUGS)
        if unknown:
            raise ValueError(f"unknown bugs: {sorted(unknown)}")
        self.bugs = frozenset(bugs)
        self.name = "reference" if not bugs else "reference with " + ", ".join(sorted(bugs))
        self.rules = AdminRules()
        self._clear()

    def exclude(self, rules: AdminRules) -> None:
        self.rules = rules

    def _clear(self) -> None:
        self.containers: dict[str, Container] = {}
        self.principals: dict[str, Principal] = {}
        self.members: dict[str, frozenset[str] | None] = {}
        self.items: dict[str, Item] = {}
        self.links_by_item: dict[str, tuple[Link, ...]] = {}    # keyed by evidence item
        self.changes: dict[str, set[Change]] = defaultdict(set)
        self.seen: dict[tuple[str, str], datetime] = {}     # last observation, deletions included
        self.separated: set[str] = set()
        self.former: dict[str, str] = {}        # container id to the id it had before
        self.sync_stopped = False
        self.sweeps: list[tuple[datetime, Scan]] = []
        self.last_batch: dict[str, datetime] = {}
        self.chunks: dict[int, _Chunk] = {}
        self.chunks_of: dict[str, list[int]] = {}
        self.postings: dict[str, dict[int, int]] = defaultdict(dict)
        self.next_chunk = 0
        self.version = 0
        self.scopes: dict[tuple[Identity, int], frozenset[str]] = {}
        self.visible: dict[tuple[frozenset[str] | None, int], tuple[frozenset[int], float]] = {}
        self.cache: dict[tuple[object, str], tuple[int, Response]] = {}
        self.cursors: dict[str, tuple[Identity, str, int]] = {}

    # Writing

    def load(self, org: Org) -> None:
        self._clear()
        for batch in org.batches:
            self._apply(batch)

    def apply(self, event: Event) -> None:
        self._apply(event.batch)

    def inject_fault(self, fault: str, event: Event | None = None) -> None:
        if fault == "sync_stopped":
            self.sync_stopped = True
            self.version += 1
            return
        if fault != "crash" or event is None:
            raise NotSupported(fault)
        if "torn_sync" in self.bugs:
            self._apply(replace(event.batch, containers=[], members={}, deleted_items=[],
                                deleted_containers=[], all_containers=None, scans=[]))
        raise Killed()

    def separate(self, identity: Identity, account_id: str) -> bool:
        self.version += 1
        self.separated.add(account_id)
        return True

    def disconnect(self, source: str) -> None:
        self.version += 1
        for item_id in [i.id for i in self.items.values() if i.source == source]:
            self._unindex(item_id)
            del self.items[item_id]
        self.containers = {i: c for i, c in self.containers.items() if c.source != source}
        self.principals = {i: p for i, p in self.principals.items() if p.source != source}
        self.seen = {k: at for k, at in self.seen.items() if not k[1].startswith(f"{source}:")}
        if "reconnect_rejoins" in self.bugs:
            self.separated.clear()

    def _current(self, kind: str, thing: str, at: datetime) -> bool:
        """Record an observation. False if something newer is already known about it."""
        seen = self.seen.get((kind, thing))
        if seen is not None and at < seen and "late_reopen" not in self.bugs:
            return False
        self.seen[kind, thing] = at
        return True

    def _apply(self, batch: SyncBatch) -> None:
        self.version += 1
        at = batch.observed_at
        self.last_batch[batch.source] = at
        for item_id in [*batch.deleted_items, *self._missing_from_scans(batch)]:
            self._remove(item_id, at)
        gone = set(batch.deleted_containers)
        if batch.all_containers is not None:
            gone |= {c.id for c in self.containers.values()
                     if c.source == batch.source and c.id not in batch.all_containers}
        for container_id in sorted(gone):
            if self._current("container", container_id, at):
                self.containers.pop(container_id, None)
                for item in [i for i in self.items.values() if i.container_id == container_id]:
                    self._remove(item.id, at)
        self.sweeps += [(at, scan) for scan in batch.scans]
        for container in batch.containers:
            if self._current("container", container.id, container.acl.observed_at):
                self.containers[container.id] = container
                if container.formerly:
                    self.former[container.id] = container.formerly
        for principal in batch.principals:
            if self._current("principal", principal.id, at):
                self.principals[principal.id] = principal
        for group, listed in batch.members.items():
            if not self._current("members", group, at):
                continue
            if listed is None and "keeps_unknown_teams" in self.bugs:
                continue
            new = None if listed is None else frozenset(listed)
            if "missed_revocation" in self.bugs:
                new = (self.members.get(group) or frozenset()) | (new or frozenset())
            self.members[group] = new
        for item in batch.items:
            if not self._swept(item, at) and self._current("item", item.id, at):
                self._store(item)
                self.links_by_item[item.id] = tuple(k for k in batch.links if item.id in k.evidence)
        for change in batch.changes:
            self.changes[change.item_id].add(change)

    def _missing_from_scans(self, batch: SyncBatch) -> list[str]:
        return [i.id for scan in batch.scans for i in self.items.values() if _lacks(scan, i)]

    def _swept(self, item: Item, at: datetime) -> bool:
        """Whether a later complete listing already showed that the item is gone."""
        return "forgets_sweeps" not in self.bugs and any(
            at < swept_at and _lacks(scan, item) for swept_at, scan in self.sweeps)

    def _store(self, item: Item) -> None:
        self._unindex(item.id)
        if "searchable_references" not in self.bugs:
            item = replace(item, body=_CHANNEL_REFERENCE.sub("#a-channel", item.body))
        self.items[item.id] = item
        text = f"{item.title}\n{item.body}"
        self.chunks_of[item.id] = []
        for start in range(0, len(text), CHUNK_CHARS):
            part = text[start:start + CHUNK_CHARS + 80]      # the overlap keeps a word on a boundary whole
            later = start > 0 and "wrong_chunk_acl" in self.bugs
            chunk = _Chunk(item.id, OPEN_CONTAINER if later else item.container_id, part, _words(part))
            self.chunks[self.next_chunk] = chunk
            self.chunks_of[item.id].append(self.next_chunk)
            for word in chunk.words:
                counts = self.postings[word]
                counts[self.next_chunk] = counts.get(self.next_chunk, 0) + 1
            self.next_chunk += 1

    def _remove(self, item_id: str, at: datetime) -> None:
        if self._current("item", item_id, at) and "soft_delete" not in self.bugs and item_id in self.items:
            self._unindex(item_id)
            del self.items[item_id]

    def _unindex(self, item_id: str) -> None:
        for chunk_id in self.chunks_of.pop(item_id, []):
            for word in set(self.chunks.pop(chunk_id).words):
                del self.postings[word][chunk_id]

    # Access

    def _scope(self, identity: Identity) -> frozenset[str]:
        key = (identity, self.version)
        if key not in self.scopes:
            mine = self._principals_of(identity)
            self.scopes[key] = frozenset(
                c.id for c in self.containers.values() if self._may_open(identity, mine, c))
            if "open_until_checked" in self.bugs:
                self.scopes[key] |= {i.container_id for i in self.items.values()} - set(self.containers)
        return self.scopes[key]

    def _principals_of(self, identity: Identity) -> frozenset[str]:
        loose = "loose_identity" in self.bugs
        mine = {p.id for p in self.principals.values() if p.kind == "user" and p.email == identity.email
                and p.id not in self.separated
                and (loose or (p.email_verified and p.active))}
        if not mine:
            return frozenset()
        while True:
            groups = {g for g, listed in self.members.items() if g not in mine and listed and listed & mine}
            if not groups:
                return frozenset(mine)
            mine |= groups

    def _may_open(self, identity: Identity, mine: frozenset[str], container: Container) -> bool:
        if self.sync_stopped and "never_stale" not in self.bugs:
            return False
        excluded = container.source in self.rules.excluded_sources or self._excluded(container.id) or (
            bool(container.parents) and all(map(self._excluded, container.parents))
            and "exclusion_by_id" not in self.bugs)
        if excluded and "ignored_admin" not in self.bugs:
            return False
        return self._person_may_open(mine, container.source, container.acl) and (
            "ignored_grant" in self.bugs or _granted(identity, container))

    def _excluded(self, container_id: str) -> bool:
        if container_id in self.rules.excluded_containers:
            return True
        before = self.former.get(container_id)
        return before is not None and "exclusion_by_id" not in self.bugs and self._excluded(before)

    def _person_may_open(self, mine: frozenset[str], source: str, acl: Acl) -> bool:
        if not acl.complete:
            return "fail_open" in self.bugs
        if mine & acl.principals:
            return True
        return acl.mode == "members" and any(
            p.source == source and p.kind == "user" and (p.is_member or "guest_as_member" in self.bugs)
            for p in (self.principals[i] for i in mine if i in self.principals))

    def _readable(self, identity: Identity, item_id: str) -> bool:
        item = self.items.get(item_id)
        return item is not None and item.container_id in self._scope(identity)

    # Reading

    def query(self, identity: Identity, text: str) -> Response:
        key = (None if "shared_cache" in self.bugs else identity, text)
        cached = self.cache.get(key)
        if cached and (cached[0] == self.version or "stale_cache" in self.bugs):
            return cached[1]
        response = self._page(identity, text, 0)
        self.cache[key] = (self.version, response)
        return response

    def exact(self, identity: Identity, text: str) -> Response:
        chunks, _ = self._visible(self._scope(identity))
        found = sorted({c.item_id for i in chunks if text.lower() in (c := self.chunks[i]).text.lower()})
        return Response(tuple(self._result(self.items[i], self.items[i].body, 1.0) for i in found[:PAGE]),
                        total=len(found))

    def next_page(self, identity: Identity, cursor: str) -> Response:
        owner, text, start = self.cursors.get(cursor, (None, "", 0))
        if owner is None or (owner != identity and "unbound_cursor" not in self.bugs):
            return Response(error="invalid cursor")
        return self._page(owner, text, start)

    def _page(self, identity: Identity, text: str, start: int) -> Response:
        if "returns_nothing" in self.bugs:
            return Response(total=0)
        scope = self._scope(identity) | ({OPEN_CONTAINER} if "wrong_chunk_acl" in self.bugs else set())
        ranked, matched = self._rank(scope, text, start + PAGE)
        page = ranked[start:start + PAGE]
        if "post_filter" in self.bugs:
            page = [(score, i) for score, i in page if self.chunks[i].container_id in scope]
        cursor = None
        everything = frozenset(self.containers) if "hidden_next_page" in self.bugs else scope
        offered = ranked if everything == scope else self._rank(everything, text, start + PAGE)[0]
        if len(offered) > start + PAGE:
            cursor = f"{identity.id}:{start + PAGE}:{text}"
            self.cursors[cursor] = (identity, text, start + PAGE)
        results = tuple(self._result(self.items[self.chunks[i].item_id], self.chunks[i].text, round(s, 6))
                        for s, i in page)
        hidden = sorted(c.name for c in self.containers.values() if c.id not in scope)
        notices = (f"Not searched: {', '.join(hidden)}",) if "names_hidden_places" in self.bugs else ()
        return Response(results=results, total=matched, cursor=cursor, notices=notices)

    def _visible(self, scope: frozenset[str] | None) -> tuple[frozenset[int], float]:
        """The chunks in a scope and their average length. No scope means every chunk."""
        if (scope, self.version) not in self.visible:
            chunks = {i: c for i, c in self.chunks.items() if scope is None or c.container_id in scope}
            average = sum(len(c.words) for c in chunks.values()) / max(1, len(chunks))
            self.visible[scope, self.version] = frozenset(chunks), max(1, average)
        return self.visible[scope, self.version]

    def _rank(self, scope: frozenset[str], text: str, wanted: int) -> tuple[list[tuple[float, int]], int]:
        """Best chunk per item by BM25, and how many items matched."""
        counted, average = self._visible(None if "shared_bm25" in self.bugs else scope)
        ranked_over, _ = self._visible(None if "post_filter" in self.bugs else scope)
        scores: dict[int, float] = defaultdict(float)
        matches: set[str] = set()     # items, the hidden ones included
        for word in sorted(set(_words(text))):
            postings = self.postings.get(word, {})
            if "hidden_count" in self.bugs:
                matches.update(self.chunks[i].item_id for i in postings)
            frequency = len(counted.intersection(postings))
            weight = math.log(1 + (len(counted) - frequency + 0.5) / (frequency + 0.5))
            for i in ranked_over.intersection(postings):
                count = postings[i]
                scores[i] += weight * count * 2.2 / (
                    count + 0.3 + 0.9 * len(self.chunks[i].words) / average)
        best: dict[str, tuple[float, int]] = {}
        ranked = sorted((-score, self.chunks[i].item_id, i) for i, score in scores.items())
        for negative, item_id, i in ranked:
            best.setdefault(item_id, (-negative, i))
        return list(best.values())[:wanted + 1], len(matches if "hidden_count" in self.bugs else best)

    def _result(self, item: Item, text: str, score: float | None = None) -> Result:
        first = self.items.get(item.thread_id or "")
        if first is not None and "hidden_thread_title" in self.bugs:
            text = f"{text}\n{first.title}"
        return Result(item.id, f"{item.title}\n{text}\n{item.author_id or ''}\n{item.url or ''}", score)

    def fetch(self, identity: Identity, item_id: str) -> Response:
        if self._readable(identity, item_id):
            return Response(results=(self._result(self.items[item_id], self.items[item_id].body),))
        if "loud_refusal" in self.bugs and item_id in self.items:
            return Response(error="forbidden")
        return Response(error="not found")

    def links(self, identity: Identity, item_id: str) -> Response:
        if not self._readable(identity, item_id):
            return Response(error="not found")
        return Response(links=tuple(sorted(
            {k for ks in self.links_by_item.values() for k in ks
             if item_id in (k.src, k.dst) and self._link_visible(identity, k)}, key=repr)))

    def _link_visible(self, identity: Identity, link: Link) -> bool:
        needed = [link.src] if "primary_source_label" in self.bugs else [link.src, link.dst, *link.evidence]
        return all(i in self.principals or self._readable(identity, i) for i in needed)

    def history(self, identity: Identity, item_id: str) -> Response:
        if not self._readable(identity, item_id) and "open_history" not in self.bugs:
            return Response(error="not found")
        return Response(changes=tuple(sorted(self.changes.get(item_id, ()), key=repr)))

    def sync_status(self, identity: Identity) -> dict[str, str]:
        scope = self._scope(identity)
        told = {c.source for c in self.containers.values() if c.id in scope or "chatty_status" in self.bugs}
        busy = "busy_freshness" in self.bugs
        return {source: str(self.last_batch[source]) if busy else "at load" for source in sorted(told)}


def _granted(identity: Identity, container: Container) -> bool:
    grant = identity.grant or Grant(private=True)
    return (
        (grant.sources is None or container.source in grant.sources)
        and (identity.session_sources is None or container.source in identity.session_sources)
        and (container.acl.mode == "members" or grant.private or container.id in grant.containers)
    )


def _lacks(scan: Scan, item: Item) -> bool:
    """Whether the listing covers the item and does not have it."""
    return (
        item.container_id == scan.container_id and item.id not in scan.ids
        and item.id.startswith(scan.id_prefix or "")
        and (scan.after is None or scan.after <= item.created_at)
        and (scan.before is None or item.created_at < scan.before)
        and _covers_kind(scan, item)
    )


def _covers_kind(scan: Scan, item: Item) -> bool:
    if scan.thread_id:
        return item.thread_id == scan.thread_id
    return scan.include_replies or item.thread_id in (None, item.id)
