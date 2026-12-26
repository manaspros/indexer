"""Shared records. Every module speaks in these types; change them only through the coordinator."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

# Ids are strings, stable across syncs, and prefixed by source: "github:repo:42", "slack:msg:C1/171.2".
# Principal ids look like "github:user:7", "slack:group:S1", "github:team:3".


@dataclass(frozen=True)
class Acl:
    """Who may read a container.

    mode "members": every active, non-guest member of the source workspace, plus `principals`.
    mode "restricted": only `principals`.
    complete=False means the reader list could not be fully read. Such a container is readable by nobody.
    """
    mode: Literal["members", "restricted"]
    principals: frozenset[str]
    observed_at: datetime
    complete: bool = True


@dataclass(frozen=True)
class Container:
    """The access boundary: Slack channel, Linear team, GitHub repository.

    An item whose readers differ from its container's (a Linear issue shared outside a private team)
    goes in a container of its own. There are no item-level ACLs.
    """
    id: str
    source: str
    kind: str
    name: str
    acl: Acl
    url: str | None = None
    # Containers this one was split from: a shared issue's team, a project's teams. Resent each time.
    # If every one of them is excluded by the admin, so is this.
    parents: frozenset[str] = frozenset()
    # The id this container had before the source changed it. The store remembers it for good, so that an
    # exclusion of the old id still holds.
    formerly: str | None = None


@dataclass(frozen=True)
class Principal:
    id: str
    source: str
    kind: Literal["user", "group"]
    name: str
    email: str | None = None
    email_verified: bool = False
    is_member: bool = True      # False for guests and outside collaborators: "members" ACLs exclude them
    active: bool = True


@dataclass(frozen=True)
class Item:
    id: str
    source: str
    container_id: str
    kind: str                   # message, issue, pull_request, comment, document, commit
    title: str
    body: str
    created_at: datetime
    updated_at: datetime
    author_id: str | None = None
    url: str | None = None
    thread_id: str | None = None    # id of the thread's first item
    status: str | None = None
    # Known names: key ("ENG-1423", "owner/repo#12"), assignee and lead (one principal id each),
    # code_owners (principal ids), due_date, priority, labels, project, linked_urls (URLs the source
    # attaches to the item). Change.field uses the same names.
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Link:
    """A relation between two items or an item and a principal. Needs both ends and all evidence visible."""
    src: str
    # Between items: mentions, closes, part_of, blocks, duplicates, supersedes.
    # From an item to a principal: assigned_to, led_by, code_owned_by. Never merged into one "owner".
    rel: str
    dst: str
    basis: Literal["recorded", "stated", "inferred"]
    evidence: tuple[str, ...]   # item ids, never empty
    # "source": sent by a connector. Whenever a batch contains an item, that batch's source links are the
    # complete set evidenced by the item, and replace the stored ones, even if the item itself is unchanged.
    # "text": resolved by the store from a Ref in the title or body.
    origin: Literal["source", "text"] = "source"


@dataclass(frozen=True)
class Ref:
    """A reference found in an item's text. The store resolves it to a Link when read, within the scope."""
    rel: str
    key: str                    # matched, ignoring case, against Item.url and properties["key"]
    basis: Literal["recorded", "stated"] = "stated"     # "recorded" for properties["linked_urls"]


@dataclass(frozen=True)
class Change:
    """One recorded field change. Follows the item's access today, not at the time."""
    item_id: str
    field: str
    old: str | None
    new: str | None
    at: datetime
    actor_id: str | None = None


@dataclass(frozen=True)
class Scan:
    """A complete listing of one container over a time window. Stored items it lacks were deleted.

    Send one only when every page was read. Applies to items with after <= created_at < before that were
    observed no later than the batch. With thread_id, only that thread's items count. With include_replies,
    every item in the window counts. With neither, only thread roots and unthreaded items count, and
    removing a root this way keeps its replies.
    """
    container_id: str
    ids: frozenset[str]
    after: datetime | None = None
    before: datetime | None = None
    thread_id: str | None = None
    include_replies: bool = False
    # Only stored items whose id starts with this count, so one unreadable list doesn't block the others.
    id_prefix: str | None = None


@dataclass
class SyncBatch:
    """Everything a connector learned in one step. Applied in one transaction, restrictions first.

    observed_at is when the source was read (or the event's own time), not when the batch is applied.
    Data observed before what is stored never grants access, reopens a container or restores a deleted item.
    """
    source: str
    observed_at: datetime
    cursor: str | None = None
    containers: list[Container] = field(default_factory=list)
    principals: list[Principal] = field(default_factory=list)
    # Full member list per group; a member may be another group.
    # A list replaces the stored one; None means it could not be read,
    # which removes the group's access until it can.
    members: dict[str, list[str] | None] = field(default_factory=dict)
    items: list[Item] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    deleted_items: list[str] = field(default_factory=list)
    deleted_containers: list[str] = field(default_factory=list)
    scans: list[Scan] = field(default_factory=list)
    # Every container of this source that exists. The store deletes the others. None unless the full list was
    # read. A container that comes back later must be backfilled again by the connector.
    all_containers: frozenset[str] | None = None


@dataclass(frozen=True)
class Grant:
    """What a person allowed one agent to use. Can only narrow the person's own access."""
    sources: frozenset[str] | None = None       # None: every source
    private: bool = False                       # allow containers whose ACL mode is "restricted"
    containers: frozenset[str] = frozenset()    # restricted containers allowed by name


@dataclass(frozen=True)
class AccessHealth:
    """Container counts for the operator. Callers never see them."""
    containers: int
    incomplete: int             # hidden because a reader list could not be read in full
    out_of_date: int            # hidden because the reader list is too old


@dataclass(frozen=True)
class AdminRules:
    """Content no agent or person may get through this system, whatever the source allows."""
    excluded_sources: frozenset[str] = frozenset()
    excluded_containers: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Caller:
    person_id: str              # from Store.person_for_email or Store.person_of
    grant: Grant = Grant()
    session_sources: frozenset[str] | None = None


@dataclass(frozen=True)
class Scope:
    """The containers one request may see. Built only by Store.resolve_scope. Empty means nothing."""
    caller: Caller
    containers: frozenset[str]
    acl_version: int


@dataclass(frozen=True)
class Chunk:
    """A searchable piece of an item. `text` can differ from the body: Slack channel mentions are masked at
    the same length, so that their ids cannot be searched for. To show a chunk, use
    item.body[chunk.start : chunk.start + len(chunk.text)] and hide what this reader may not see.
    """
    id: int
    item_id: str
    container_id: str
    ord: int
    start: int                  # character offset in Item.body
    prefix: str                 # title and location, indexed with the text
    text: str


@dataclass(frozen=True)
class Filters:
    sources: frozenset[str] | None = None
    kinds: frozenset[str] | None = None
    after: datetime | None = None       # after <= Item.updated_at < before
    before: datetime | None = None


@dataclass(frozen=True)
class Hit:
    chunk_id: int
    item_id: str
    score: float


class Hits(list[Hit]):
    """Ranked hits. complete is False if an index stopped checking phrases early, so that more
    matches may exist. It depends on readable chunks only."""
    complete = True


@dataclass(frozen=True)
class SearchRequest:
    queries: tuple[str, ...]                    # 1 to 3
    exact: tuple[str, ...] = ()                 # terms or phrases that must all appear
    filters: Filters = Filters()
    limit: int = 10
    offset: int = 0
    within: frozenset[str] | None = None        # item ids of an earlier result
    reason: str | None = None                   # used for dense search only


@dataclass(frozen=True)
class SearchPage:
    hits: list[Hit]                             # already cut to offset and limit
    candidates: int                             # readable chunks ranked
    exact_matches: int | None = None            # readable chunks with every exact term; None if none asked
    degraded: tuple[str, ...] = ()              # optional parts that were unavailable, such as "reranker"
    exact_complete: bool = True                 # False: exact_matches is a minimum, some were not checked


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    principals: frozenset[str]
