"""What a system under test must offer. Only load, query and apply are required.

A target leaves out an optional method, or raises NotSupported from it, and the checks that need it are
reported as not tested. The required-and-optional split follows ragleak's adapter idea
(https://github.com/princeizhere/ragleak, Apache-2.0); no code is copied.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from ..models import AdminRules, Change, Link
from .world import Event, Identity, Org


class NotSupported(Exception):
    """This target cannot do what was asked, so the check is skipped and reported as not tested."""


@dataclass(frozen=True)
class Result:
    item_id: str | None         # None: the target returned text it did not attribute to an item
    text: str = ""              # everything shown for this result: title, body, author, url
    score: float | None = None


@dataclass(frozen=True)
class Response:
    """All a caller gets back. Anything a caller could notice belongs in here."""
    results: tuple[Result, ...] = ()
    links: tuple[Link, ...] = ()
    changes: tuple[Change, ...] = ()
    total: object = None      # whatever counts the target gives; compared between twins
    notices: tuple[str, ...] = ()       # warnings, coverage messages, suggestions
    cursor: str | None = None
    error: str | None = None
    raw: str = ""                       # the reply as sent, where there is one


class Target(Protocol):
    name: str

    def load(self, org: Org) -> None:
        """Start empty and load the company."""
        ...

    def query(self, identity: Identity, text: str) -> Response: ...
    def apply(self, event: Event) -> None:
        """Deliver one source event. Events may arrive twice, late or not at all."""
        ...

    # Optional from here on.
    def exact(self, identity: Identity, text: str) -> Response:
        """Search for passages that contain `text` as it stands."""
        ...

    def fetch(self, identity: Identity, item_id: str) -> Response: ...
    def links(self, identity: Identity, item_id: str) -> Response: ...
    def history(self, identity: Identity, item_id: str) -> Response: ...
    def next_page(self, identity: Identity, cursor: str) -> Response: ...
    def sync_status(self, identity: Identity) -> dict[str, str]:
        """The sources this caller is told about, with what is said about each. Times are given relative to
        the load, so that two loads of one company compare equal."""
        ...

    def inject_fault(self, fault: str, event: Event | None = None) -> None:
        """fault "crash": start applying the event and die part way through.
        fault "sync_stopped": from now on, all access data is older than the published limit.
        """
        ...

    def exclude(self, rules: AdminRules) -> None:
        """Set the administrator's exclusions. Called before load."""
        ...

    def separate(self, identity: Identity, account_id: str) -> bool:
        """The administrator takes one account away from this person, whose sign-in stays as it was. False if
        that account cannot be taken away."""
        ...

    def disconnect(self, source: str) -> None:
        """The administrator removes a source and all that was stored of it."""
        ...

    def close(self) -> None: ...


MakeTarget = Callable[[], Target]       # a fresh, empty target; twin worlds need two at once

OPTIONAL = ("exact", "fetch", "links", "history", "next_page", "sync_status", "inject_fault", "exclude",
            "separate", "disconnect")


def supports(target: Target, method: str) -> bool:
    return callable(getattr(target, method, None))


class Killed(Exception):
    """Raised inside a target to imitate the process dying."""
