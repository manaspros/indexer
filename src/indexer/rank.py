"""The search pipeline: candidates, fusion, optional reranking, access recheck."""
from __future__ import annotations

import json
import logging
import math
from collections import Counter
from collections.abc import Collection, Sequence
from contextlib import closing
from dataclasses import dataclass
from typing import Literal

from .dense import ExactDense
from .models import Chunk, Hit, Scope, SearchPage, SearchRequest
from .ports import ChunkIndex, Embedder, Reranker, Store

log = logging.getLogger(__name__)

_MAX_QUERIES = 3
_ALL = 1_000_000        # "no limit" for an index search
# Names used in SearchPage.degraded.
DENSE = "dense"
DENSE_INCOMPLETE = "dense_incomplete"       # some readable chunks have no vector yet
RERANKER = "reranker"


@dataclass(frozen=True)
class SearchConfig:
    """Defaults are untuned starting points. Sweep them on labelled questions."""
    candidates: int = 200           # chunks taken from each index
    fusion: Literal["rrf", "weighted"] = "rrf"
    rrf_k: int = 60
    dense_weight: float = 0.5       # weighted fusion only: 0 is keyword only, 1 is dense only
    rerank_depth: int = 50
    per_item: int = 2               # chunks per item in the results

    def __post_init__(self) -> None:
        if self.fusion not in ("rrf", "weighted"):
            raise ValueError(f"unknown fusion {self.fusion!r}")
        if not 0 <= self.dense_weight <= 1:
            raise ValueError("dense_weight must be between 0 and 1")
        if min(self.candidates, self.rerank_depth, self.per_item) < 1 or self.rrf_k < 0:
            raise ValueError("candidates, rerank_depth and per_item must be at least 1, rrf_k at least 0")


class SearchPipeline:
    """Implements ports.Searcher.

    Everything returned depends only on what the scope can read. Hit.score is 1 / position in the
    ranking, not a model's score. Dense search and reranking are optional: when one is missing or
    fails, the rest still runs and SearchPage.degraded names it. Keyword search is not optional.
    """

    def __init__(self, store: Store, lexical: ChunkIndex, dense: ExactDense | None = None,
                 embedder: Embedder | None = None, reranker: Reranker | None = None,
                 config: SearchConfig = SearchConfig()) -> None:
        """`embedder` embeds queries. It defaults to the one in `dense`, and must be the same model."""
        self.store = store
        self.lexical = lexical
        self.dense = dense
        self.embedder = embedder or (dense.embedder if dense else None)
        if dense and self.embedder.name != dense.embedder.name:
            raise ValueError("queries and documents need the same embedder")
        self.reranker = reranker
        self.config = config

    def search(self, scope: Scope, request: SearchRequest) -> SearchPage:
        queries = [query for query in request.queries if query.strip()]
        # Quotes mark phrases in a keyword query, so a term cannot contain them.
        exact = [term.replace('"', " ").strip() for term in request.exact]
        if not all(exact):
            raise ValueError("an exact term is empty")
        if not queries and not exact:
            raise ValueError("a search needs a query or an exact term")
        if len(queries) > _MAX_QUERIES:
            raise ValueError(f"at most {_MAX_QUERIES} queries")
        degraded: list[str] = []
        lexical, dense, matches = self._candidates(scope, request, queries, exact, degraded)

        # Dropped before fusion, so a hit outside the scope cannot affect the order either.
        chunks = self._readable(scope, [hit for hits in (*lexical, *dense) for hit in hits])
        lexical, dense = ([[hit for hit in hits if hit.chunk_id in chunks] for hits in lists]
                          for lists in (lexical, dense))
        ranked = [chunks[hit.chunk_id] for hit in fuse(lexical, dense, self.config)]
        ranked = self._rerank("\n".join(queries or exact), ranked, degraded)

        # Last, because reranking takes long enough for access to change.
        allowed = self.store.recheck(
            scope, list({chunk.item_id for chunk in ranked} | {hit.item_id for hit in matches or ()}))
        ranked = [chunk for chunk in ranked if chunk.item_id in allowed]
        return SearchPage(
            hits=self._page(ranked, request.offset, request.limit),
            candidates=len(ranked),
            exact_matches=None if matches is None else sum(hit.item_id in allowed for hit in matches),
            degraded=tuple(degraded))

    def _candidates(self, scope: Scope, request: SearchRequest, queries: list[str], exact: list[str],
                    degraded: list[str]) -> tuple[list[list[Hit]], list[list[Hit]], list[Hit] | None]:
        """Rankings from keyword and dense search, and every chunk with all exact terms if any were asked."""
        vectors = self._query_vectors(scope, request, queries, degraded)
        limit = self.config.candidates
        filters = request.filters
        lexical: list[list[Hit]] = []
        dense: list[list[Hit]] = []
        matches: list[Hit] | None = None
        only: Collection[int] | None = None
        with closing(self.store.read()) as db:
            if exact:
                quoted = " ".join(f'"{term}"' for term in exact)
                matches = self.lexical.search(db, scope, quoted, _ALL, filters)
                if request.within is not None:
                    matches = [hit for hit in matches if hit.item_id in request.within]
                only = {hit.chunk_id for hit in matches}
                lexical.append(matches[:limit])
            elif request.within is not None:
                rows = db.execute("SELECT id FROM chunks WHERE item_id IN (SELECT value FROM json_each(?))",
                                  (json.dumps(sorted(request.within)),))
                only = {id for (id,) in rows}

            for query in queries:
                if only is None:
                    lexical.append(self.lexical.search(db, scope, query, limit, filters))
                elif only:
                    hits = self.lexical.search(db, scope, query, _ALL, filters)
                    lexical.append([hit for hit in hits if hit.chunk_id in only][:limit])
            if vectors:
                try:
                    dense = [self.dense.search_vector(db, scope, vector, limit, filters, only)
                             for vector in vectors]
                    if self.dense.incomplete(db, scope):
                        degraded.append(DENSE_INCOMPLETE)
                except Exception as exc:
                    dense = []
                    _failed(DENSE, exc, degraded)
        return lexical, dense, matches

    def _query_vectors(self, scope: Scope, request: SearchRequest, queries: list[str],
                       degraded: list[str]) -> list[Sequence[float]]:
        """Runs before the snapshot opens, because a hosted model can be slow."""
        if self.dense is None:
            degraded.append(DENSE)
            return []
        if not scope.containers:
            return []
        try:
            return [self.embedder.query(f"{query}\n{request.reason}" if request.reason else query)
                    for query in queries]
        except Exception as exc:
            _failed(DENSE, exc, degraded)
            return []

    def _readable(self, scope: Scope, hits: Sequence[Hit]) -> dict[int, Chunk]:
        items = {hit.chunk_id: hit.item_id for hit in hits}
        if not items:
            return {}
        chunks = self.store.chunks(scope, list(items))
        allowed = self.store.recheck(scope, list({chunk.item_id for chunk in chunks.values()}))
        return {id: chunk for id, chunk in chunks.items()
                if chunk.container_id in scope.containers and chunk.item_id in allowed
                and chunk.item_id == items.get(id)}

    def _rerank(self, query: str, ranked: list[Chunk], degraded: list[str]) -> list[Chunk]:
        if self.reranker is None:
            degraded.append(RERANKER)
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
            _failed(RERANKER, exc, degraded)
            return ranked
        order = sorted(range(len(top)), key=lambda i: (-scores[i], i))
        return [top[i] for i in order] + rest

    def _page(self, ranked: list[Chunk], offset: int, limit: int) -> list[Hit]:
        taken: Counter[str] = Counter()
        hits: list[Hit] = []
        for chunk in ranked:
            taken[chunk.item_id] += 1
            if taken[chunk.item_id] <= self.config.per_item:
                hits.append(Hit(chunk.id, chunk.item_id, 1 / (len(hits) + 1)))
        start = max(offset, 0)
        return hits[start:start + max(limit, 0)]


def fuse(lexical: Sequence[Sequence[Hit]], dense: Sequence[Sequence[Hit]], config: SearchConfig) -> list[Hit]:
    """Merge rankings, one per query from each index. The scores order chunks and mean nothing else."""
    if config.fusion == "rrf":
        parts = [_reciprocal_ranks(hits, config.rrf_k) for hits in (*lexical, *dense)]
    else:
        # Scaled from each scorer's lowest possible value: 0 for BM25, -1 for cosine.
        # Each index shares its weight among its rankings, so more queries do not shift the balance.
        parts = [_scaled(hits, 0.0, (1 - config.dense_weight) / len(lexical)) for hits in lexical]
        parts += [_scaled(hits, -1.0, config.dense_weight / len(dense)) for hits in dense]
    items = {hit.chunk_id: hit.item_id for hits in (*lexical, *dense) for hit in hits}
    fused = [Hit(id, item, sum(part.get(id, 0.0) for part in parts)) for id, item in items.items()]
    return sorted(fused, key=lambda hit: (-hit.score, hit.item_id, hit.chunk_id))


def _reciprocal_ranks(hits: Sequence[Hit], k: int) -> dict[int, float]:
    return {hit.chunk_id: 1 / (k + rank) for rank, hit in enumerate(hits, 1)}


def _scaled(hits: Sequence[Hit], lowest: float, weight: float) -> dict[int, float]:
    spread = max((hit.score for hit in hits), default=lowest) - lowest
    if spread <= 0:
        return {hit.chunk_id: 0.0 for hit in hits}
    return {hit.chunk_id: weight * (hit.score - lowest) / spread for hit in hits}


def _failed(part: str, exc: Exception, degraded: list[str]) -> None:
    """Only the exception's class is logged, because messages can quote content or keys."""
    log.warning("%s failed: %s", part, type(exc).__name__)
    degraded.append(part)
