"""What every storage design offers, so that one program can measure and check them all.

Containers are numbers from 0 and are the access boundary, as in the product. Passages are cut by the
product's chunker and tokenised for BM25 by the product's tokeniser, so designs differ in storage only.
"""
from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, Protocol

from indexer.chunking import chunk_item
from indexer.models import Item

K1, B = 0.9, 0.4        # as indexer.lexical.ScopedBM25


@dataclass(frozen=True)
class Doc:
    id: str
    container: int
    title: str
    body: str


class Hit(NamedTuple):
    passage: object     # the design's own passage id
    item: str
    score: float


class Missing(RuntimeError):
    """A package or extension the design needs is not there. The run skips the design."""


class NotBuilt(NotImplementedError):
    """The design is planned but has no code yet."""


class Design(Protocol):
    def __init__(self, folder: Path) -> None:
        """Open what is stored in folder, or start empty."""

    def load(self, batches: Iterable[Sequence[Doc]]) -> None:
        """Bulk load into an empty design, and build whatever indexes its documentation asks for."""

    def grant(self, reader: str, containers: Collection[int]) -> None: ...
    def revoke(self, reader: str, container: int) -> None:
        """Remove one container from a reader."""

    def readable(self, reader: str) -> frozenset[int]: ...

    def search(self, query: str, containers: Collection[int], limit: int) -> list[Hit]:
        """Best first, only from these containers. Safe to call from several threads."""

    def read(self, passages: Sequence[object], containers: Collection[int]) -> dict[object, str]:
        """Text by passage id. Ids outside these containers are simply absent."""

    def update(self, docs: Sequence[Doc]) -> None:
        """Store these documents, replacing any with the same id. Searches see them on return."""

    def remove(self, item: str) -> None: ...

    def settle(self) -> None:
        """Whatever upkeep the design recommends after writes."""

    def close(self) -> None: ...


def item_of(doc: Doc, at: datetime | None = None) -> Item:
    at = at or datetime(2026, 1, 1, tzinfo=UTC)
    return Item(f"erb:{doc.id}", "erb", f"erb:c:{doc.container}", "document", doc.title, doc.body,
                at, at)


def passages(doc: Doc) -> list[tuple[str, str]]:
    """(prefix, text) pairs, exactly those the product's store would make."""
    return [(piece.prefix, piece.text) for piece in chunk_item(item_of(doc), f"c{doc.container}")]
