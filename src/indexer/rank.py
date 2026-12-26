"""The search pipeline: candidates, fusion, optional reranking, access recheck, results."""
from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from typing import Literal

from .models import Chunk, Filters, Hit, Item, Scope
from .ports import ChunkIndex, Embedder, Reranker, Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SearchConfig:
    """Defaults are untuned starting points. Sweep them on labelled questions."""
    candidates: int = 200           # chunks taken from each index
    fusion: Literal["rrf", "weighted"] = "rrf"
    rrf_k: int = 60
    dense_weight: float = 0.5       # weighted fusion only: 0 is keyword only, 1 is dense only
    rerank_depth: int = 50
    per_item: int = 2               # passages per item

    def __post_init__(self) -> None:
        if self.fusion not in ("rrf", "weighted"):
            raise ValueError(f"unknown fusion {self.fusion!r}")
        if not 0 <= self.dense_weight <= 1:
            raise ValueError("dense_weight must be between 0 and 1")
        if min(self.candidates, self.rerank_depth, self.per_item) < 1 or self.rrf_k < 0:
            raise ValueError("candidates, rerank_depth and per_item must be at least 1, rrf_k at least 0")


@dataclass(frozen=True)
class Passage:
    chunk_id: int
    start: int                  # character offset in Item.body
    text: str


@dataclass(frozen=True)
class SearchResult:
    item: Item
    passages: tuple[Passage, ...]       # best first


@dataclass(frozen=True)
class SearchResponse:
    """Safe to show the caller: it holds no scores and no counts of what was left out."""
    results: tuple[SearchResult, ...]
    used: tuple[str, ...] = ()
    # Part to reason, for "dense" and "rerank": "not configured", "failed" or "incomplete".
    degraded: dict[str, str] = field(default_factory=dict)


class SearchPipeline:
    def __init__(self, store: Store, lexical: ChunkIndex, dense: ChunkIndex | None = None,
                 embedder: Embedder | None = None, reranker: Reranker | None = None,
                 config: SearchConfig = SearchConfig()) -> None:
        """With an embedder, dense must be an ExactDense. Without one, dense embeds the query itself."""
        self.store = store
        self.lexical = lexical
        self.dense = dense
        self.embedder = embedder
        self.reranker = reranker
        self.config = config

    def search(self, scope: Scope, query: str, limit: int = 10, filters: Filters = Filters()) -> SearchResponse:
        """At most `limit` items, best first."""
        if not scope.containers or limit <= 0:
            return SearchResponse(())
        used, degraded = ["lexical"], {}
        lexical, dense = self._candidates(scope, query, filters, used, degraded)

        # Dropped before fusion, so a hit outside the scope cannot affect the order either.
        chunks = self._readable_chunks(scope, [*lexical, *dense])
        lexical, dense = ([hit for hit in hits if hit.chunk_id in chunks] for hits in (lexical, dense))
        ranked = [chunks[hit.chunk_id] for hit in fuse(lexical, dense, self.config)]

        ranked = self._rerank(query, ranked, used, degraded)
        return SearchResponse(self._results(scope, ranked, limit), tuple(used), degraded)

    def _candidates(self, scope: Scope, query: str, filters: Filters, used: list[str],
                    degraded: dict[str, str]) -> tuple[list[Hit], list[Hit]]:
        limit = self.config.candidates
        vector = None
        run_dense = self.dense is not None
        if not run_dense:
            degraded["dense"] = "not configured"
        elif self.embedder is not None:
            try:    # before the snapshot opens: a hosted model can be slow
                vector = self.embedder.query(query)
            except Exception as exc:
                run_dense = _failed("dense", exc, degraded)

        dense: list[Hit] = []
        with closing(self.store.read()) as db:
            lexical = self.lexical.search(db, scope, query, limit, filters)
            if run_dense:
                try:
                    if vector is None:
                        dense = self.dense.search(db, scope, query, limit, filters)
                    else:
                        dense = self.dense.search_vector(db, scope, vector, self.embedder.name, limit, filters)
                    incomplete = getattr(self.dense, "incomplete", None)
                    if incomplete and incomplete(db, scope):
                        degraded["dense"] = "incomplete"
                    used.append("dense")
                except Exception as exc:
                    dense = []
                    _failed("dense", exc, degraded)
        return lexical, dense

    def _readable_chunks(self, scope: Scope, hits: Sequence[Hit]) -> dict[int, Chunk]:
        items = {hit.chunk_id: hit.item_id for hit in hits}
        chunks = self.store.chunks(scope, list(items))
        allowed = self.store.recheck(scope, list({chunk.item_id for chunk in chunks.values()}))
        return {id: chunk for id, chunk in chunks.items()
                if chunk.container_id in scope.containers and chunk.item_id in allowed
                and chunk.item_id == items.get(id)}

    def _rerank(self, query: str, ranked: list[Chunk], used: list[str],
                degraded: dict[str, str]) -> list[Chunk]:
        if self.reranker is None:
            degraded["rerank"] = "not configured"
            return ranked
        top, rest = ranked[:self.config.rerank_depth], ranked[self.config.rerank_depth:]
        if not top:
            return ranked
        try:
            texts = [f"{chunk.prefix}\n{chunk.text}" if chunk.prefix else chunk.text for chunk in top]
            scores = [float(score) for score in self.reranker.scores(query, texts)]
            if len(scores) != len(top) or not all(map(math.isfinite, scores)):
                raise ValueError("the reranker returned missing or invalid scores")
        except Exception as exc:
            _failed("rerank", exc, degraded)
            return ranked
        used.append("rerank")
        order = sorted(range(len(top)), key=lambda i: (-scores[i], i))
        return [top[i] for i in order] + rest

    def _results(self, scope: Scope, ranked: list[Chunk], limit: int) -> tuple[SearchResult, ...]:
        passages: dict[str, list[Passage]] = {}
        for chunk in ranked:
            found = passages.setdefault(chunk.item_id, [])
            if len(found) < self.config.per_item:
                found.append(Passage(chunk.id, chunk.start, chunk.text))
        items = self.store.items(scope, list(passages))
        # Last, because reranking takes long enough for access to change. Items after the cut fill gaps.
        allowed = self.store.recheck(scope, list(items))
        order = [item_id for item_id in passages if item_id in items and item_id in allowed]
        return tuple(SearchResult(items[item_id], tuple(passages[item_id])) for item_id in order[:limit])


def fuse(lexical: Sequence[Hit], dense: Sequence[Hit], config: SearchConfig) -> list[Hit]:
    """Merge two rankings. The scores are for ordering only and stay inside the pipeline."""
    if config.fusion == "rrf":
        parts = [_reciprocal_ranks(hits, config.rrf_k) for hits in (lexical, dense)]
    else:
        # Scaled from each scorer's lowest possible value: 0 for BM25, -1 for cosine.
        parts = [_scaled(lexical, 0.0, 1 - config.dense_weight), _scaled(dense, -1.0, config.dense_weight)]
    items = {hit.chunk_id: hit.item_id for hit in (*lexical, *dense)}
    fused = [Hit(id, item, sum(part.get(id, 0.0) for part in parts)) for id, item in items.items()]
    return sorted(fused, key=lambda hit: (-hit.score, hit.item_id, hit.chunk_id))


def _reciprocal_ranks(hits: Sequence[Hit], k: int) -> dict[int, float]:
    return {hit.chunk_id: 1 / (k + rank) for rank, hit in enumerate(hits, 1)}


def _scaled(hits: Sequence[Hit], lowest: float, weight: float) -> dict[int, float]:
    spread = max((hit.score for hit in hits), default=lowest) - lowest
    if spread <= 0:
        return {hit.chunk_id: 0.0 for hit in hits}
    return {hit.chunk_id: weight * (hit.score - lowest) / spread for hit in hits}


def _failed(part: str, exc: Exception, degraded: dict[str, str]) -> bool:
    """Record a failure. Only the class is logged, because messages can quote content or keys."""
    log.warning("%s failed: %s", part, type(exc).__name__)
    degraded[part] = "failed"
    return False
