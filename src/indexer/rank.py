"""The search pipeline: candidates, fusion, optional reranking, access recheck."""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from itertools import chain, zip_longest
from typing import Literal, NamedTuple

from .dense import ExactDense
from .knowledge import exact_items, text_keys
from .lexical import holds_phrase
from .models import Chunk, Filters, Hit, Hits, Scope, SearchPage, SearchRequest
from .neighbours import Splitter, pairs, share
from .ports import ChunkIndex, Embedder, Reranker, Store

log = logging.getLogger(__name__)

_MAX_QUERIES = 3
_ALL = 1_000_000        # "no limit" for an index search
# Names used in SearchPage.degraded.
DENSE = "dense"
DENSE_INCOMPLETE = "dense_incomplete"       # some readable chunks have no vector yet
RERANKER = "reranker"
# A keyword index requires a phrase between these, so text from outside is never passed on with them.
_QUOTES = str.maketrans(dict.fromkeys('"“”', " "))
_QUOTED = re.compile(r'"([^"]+)"|“([^”]+)”')


@dataclass(frozen=True)
class SearchConfig:
    """Defaults are untuned starting points. Sweep them on labelled questions."""
    candidates: int = 200           # chunks taken from each index
    fusion: Literal["rrf", "weighted"] = "rrf"
    rrf_k: int = 60
    dense_weight: float = 0.5       # weighted fusion only: 0 is keyword only, 1 is dense only
    rerank_depth: int = 50
    per_item: int = 2               # chunks per item. The second one comes after all other items
    per_thread: int | None = 3      # results per thread before its rest moves to the end. None: no limit
    neighbour_boost: float = 0.5    # raises the keyword score of chunks that keep a query's words together
    phrase_boost: float = 0.0       # raises the fused score of chunks holding a phrase quoted in a query
    named_items: bool = True        # put items named by id, key or URL first, and let exact terms name them

    def __post_init__(self) -> None:
        if self.fusion not in ("rrf", "weighted"):
            raise ValueError(f"unknown fusion {self.fusion!r}")
        if not 0 <= self.dense_weight <= 1:
            raise ValueError("dense_weight must be between 0 and 1")
        if not (0 <= self.phrase_boost < math.inf and 0 <= self.neighbour_boost < math.inf):
            raise ValueError("phrase_boost and neighbour_boost must be at least 0")
        per_thread = 1 if self.per_thread is None else self.per_thread
        if min(self.candidates, self.rerank_depth, self.per_item, per_thread) < 1 or self.rrf_k < 0:
            raise ValueError("candidates, rerank_depth, per_item and per_thread must be at least 1, "
                             "rrf_k at least 0")


class _Candidates(NamedTuple):
    lexical: list[list[Hit]]        # one ranking per query, and one for the exact terms
    dense: list[list[Hit]]
    matches: list[Hit] | None       # every chunk that matches all exact terms, if any were asked
    named: list[Hit]                # the first acceptable chunk of each named item, in the order named
    complete: bool                  # no keyword lookup stopped before checking every possible phrase match


class SearchPipeline:
    """Implements ports.Searcher.

    Everything returned depends only on what the scope can read. Hit.score is 1 / position in the
    ranking, not a model's score. Dense search and reranking are optional: when one that is
    switched on fails, the rest still runs and SearchPage.degraded names it. One that is off is
    not named, because results are then complete. Keyword search is not optional.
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
        exact = [term.translate(_QUOTES).strip() for term in request.exact]
        if not all(exact):
            raise ValueError("an exact term is empty")
        if not queries and not exact:
            raise ValueError("a search needs a query or an exact term")
        if len(queries) > _MAX_QUERIES:
            raise ValueError(f"at most {_MAX_QUERIES} queries")
        degraded: list[str] = []
        lexical, dense, matches, named, complete = self._candidates(scope, request, queries, exact, degraded)

        # Dropped before fusion, so a hit outside the scope cannot affect the order either.
        chunks = self._readable(scope, [hit for hits in (*lexical, *dense, named) for hit in hits])
        lexical, dense = ([[hit for hit in hits if hit.chunk_id in chunks] for hits in lists]
                          for lists in (lexical, dense))
        first_query = 1 if exact else 0         # the ranking for the exact terms comes before the queries
        lexical[first_query:] = self._boost_neighbours(queries, lexical[first_query:], chunks)
        fused = self._boost_phrases(queries, fuse(lexical, dense, self.config), chunks)
        ranked = [chunks[hit.chunk_id] for hit in fused]
        ranked = self._rerank("\n".join(queries or exact), ranked, degraded)
        first = _best_chunks([hit.item_id for hit in named],
                             [*ranked, *(chunks[hit.chunk_id] for hit in named if hit.chunk_id in chunks)])
        ranked = [*first, *(chunk for chunk in ranked if chunk not in first)]
        threads = self._threads(scope, ranked)

        # Last, because reranking takes long enough for access to change.
        allowed = self.store.recheck(
            scope, list({chunk.item_id for chunk in ranked} | {hit.item_id for hit in matches or ()}))
        ranked = [chunk for chunk in ranked if chunk.item_id in allowed]
        return SearchPage(
            hits=self._page(ranked, {chunk.id for chunk in first}, threads, request.offset, request.limit),
            candidates=len(ranked),
            exact_matches=None if matches is None else sum(hit.item_id in allowed for hit in matches),
            exact_complete=complete,
            degraded=tuple(degraded))

    def _candidates(self, scope: Scope, request: SearchRequest, queries: list[str], exact: list[str],
                    degraded: list[str]) -> _Candidates:
        words = [query.translate(_QUOTES) for query in queries]
        named_by = [self._named(scope, text) for text in (*words, *exact)]
        # A term can match an item by name only if the whole term is the name, not a phrase around it.
        exact_named = [{id for id in ids if _is_name(term, id)}
                       for term, ids in zip(exact, named_by[len(queries):], strict=True)]
        vectors = self._query_vectors(scope, request, queries, degraded)
        limit = self.config.candidates
        filters = request.filters
        lexical: list[list[Hit]] = []
        dense: list[list[Hit]] = []
        matches: list[Hit] | None = None
        only: Collection[int] | None = None
        complete = True
        with closing(self.store.read()) as db:

            def find(query: str, limit: int) -> Hits:
                nonlocal complete
                hits = self.lexical.search(db, scope, query, limit, filters)
                complete = complete and hits.complete
                return hits

            named = _item_chunks(db, list(dict.fromkeys(id for ids in named_by for id in ids)),
                                 filters, request.within)
            if exact:
                matches = find(" ".join(f'"{term}"' for term in exact), _ALL)
                if request.within is not None:
                    matches = [hit for hit in matches if hit.item_id in request.within]
                matches = [*matches, *_matched_by_name(find, exact, exact_named, named, matches)]
                only = {hit.chunk_id for hit in matches}
                named = [hit for hit in named if hit.chunk_id in only]
                lexical.append(matches[:limit])
            elif request.within is not None:
                rows = db.execute("SELECT id FROM chunks WHERE item_id IN (SELECT value FROM json_each(?))",
                                  (json.dumps(sorted(request.within)),))
                only = {id for (id,) in rows}

            for query in words:
                if only is None:
                    lexical.append(find(query, limit))
                elif only:
                    lexical.append([hit for hit in find(query, _ALL) if hit.chunk_id in only][:limit])
            if vectors:
                try:
                    dense = [self.dense.search_vector(db, scope, vector, limit, filters, only)
                             for vector in vectors]
                    if self.dense.incomplete(db, scope):
                        degraded.append(DENSE_INCOMPLETE)
                except Exception as exc:
                    dense = []
                    _failed(DENSE, exc, degraded)
        return _Candidates(lexical, dense, matches, _first_per_item(named), complete)

    def _named(self, scope: Scope, text: str) -> list[str]:
        """Readable items the text names, in the order named."""
        if not self.config.named_items:
            return []
        found = exact_items(self.store, scope, text)
        if len(found) > 1:      # exact_items promises no order, but keys and URLs have no spaces
            in_order = [id for word in text.split() for id in exact_items(self.store, scope, word)]
            found = list(dict.fromkeys([*(id for id in in_order if id in found), *found]))
        return found

    def _query_vectors(self, scope: Scope, request: SearchRequest, queries: list[str],
                       degraded: list[str]) -> list[Sequence[float]]:
        """Runs before the snapshot opens, because a hosted model can be slow."""
        if self.dense is None or not scope.containers:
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

    def _boost_neighbours(self, queries: list[str], rankings: list[list[Hit]],
                          chunks: dict[int, Chunk]) -> list[list[Hit]]:
        """Reads only the texts of these readable chunks, so what others hold cannot matter."""
        wanted = [pairs(Splitter().words(query)) for query in queries]
        if not self.config.neighbour_boost or not any(wanted):
            return rankings
        # The best of every ranking first, because splitting texts stops at a fixed amount of work.
        words: dict[int, list[str]] = {}
        splitter = Splitter()
        for hit in chain.from_iterable(zip_longest(*rankings)):
            if hit is not None and hit.chunk_id not in words:
                chunk = chunks[hit.chunk_id]
                words[hit.chunk_id] = splitter.words(f"{chunk.prefix}\n{chunk.text}")

        def boosted(hit: Hit, mine: frozenset[tuple[str, str]]) -> Hit:
            return replace(hit, score=hit.score * (
                1 + self.config.neighbour_boost * share(mine, words[hit.chunk_id])))

        # Without rankings there is nothing to pair the queries with. Equal scores keep their order.
        return [sorted((boosted(hit, mine) for hit in hits), key=lambda hit: -hit.score)
                for mine, hits in zip(wanted, rankings, strict=False)]

    def _boost_phrases(self, queries: list[str], fused: list[Hit], chunks: dict[int, Chunk]) -> list[Hit]:
        phrases = [a or b for query in queries for a, b in _QUOTED.findall(query)]
        if not self.config.phrase_boost or not phrases:
            return fused

        def score(hit: Hit) -> float:
            chunk = chunks[hit.chunk_id]
            held = any(holds_phrase(t, phrase) for phrase in phrases for t in (chunk.prefix, chunk.text))
            return hit.score * (1 + self.config.phrase_boost * held)

        return sorted(fused, key=score, reverse=True)       # equal scores keep their order

    def _rerank(self, query: str, ranked: list[Chunk], degraded: list[str]) -> list[Chunk]:
        if self.reranker is None:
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

    def _threads(self, scope: Scope, ranked: list[Chunk]) -> dict[str, str]:
        if self.config.per_thread is None or not ranked:
            return {}
        items = self.store.items(scope, list({chunk.item_id for chunk in ranked}))
        return {id: item.thread_id or id for id, item in items.items()}

    def _page(self, ranked: list[Chunk], first: set[int], threads: dict[str, str],
              offset: int, limit: int) -> list[Hit]:
        """The best chunk of each item, then what threads have beyond per_thread, then further chunks.

        Nothing within per_item is dropped, so paging still reaches all of it."""
        per_item: Counter[str] = Counter()
        per_thread: Counter[str] = Counter()
        shown: list[Chunk] = []
        later: list[Chunk] = []
        further: list[Chunk] = []
        for chunk in ranked:
            per_item[chunk.item_id] += 1
            if per_item[chunk.item_id] > 1:
                if per_item[chunk.item_id] <= self.config.per_item:
                    further.append(chunk)
                continue
            thread = threads.get(chunk.item_id, chunk.item_id)
            per_thread[thread] += 1
            fits = self.config.per_thread is None or per_thread[thread] <= self.config.per_thread
            (shown if fits or chunk.id in first else later).append(chunk)
        hits = [Hit(chunk.id, chunk.item_id, 1 / n) for n, chunk in enumerate(shown + later + further, 1)]
        start = max(offset, 0)
        return hits[start:start + max(limit, 0)]


def _matched_by_name(find: Callable[[str, int], Hits], exact: list[str], exact_named: list[set[str]],
                     named: list[Hit], matches: list[Hit]) -> list[Hit]:
    """Chunks that meet every exact term, but at least one only because the term names their item."""
    have = {hit.chunk_id for hit in matches}
    extra = [hit for hit in named
             if hit.chunk_id not in have and any(hit.item_id in ids for ids in exact_named)]
    for term, ids in zip(exact, exact_named, strict=True):
        if any(hit.item_id not in ids for hit in extra):
            with_term = {hit.chunk_id for hit in find(f'"{term}"', _ALL)}
            extra = [hit for hit in extra if hit.item_id in ids or hit.chunk_id in with_term]
    return extra


def _is_name(term: str, item_id: str) -> bool:
    return (term == item_id or text_keys(term, any_case=True) == [term]
            or re.fullmatch(r"https?://\S+", term) is not None)


def _item_chunks(db: sqlite3.Connection, ids: list[str], filters: Filters,
                 within: Collection[str] | None) -> list[Hit]:
    """Every chunk of these items that passes the filters, in the order of `ids`, then of the text."""
    wanted = [id for id in ids if within is None or id in within]
    if not wanted:
        return []
    sql = ("SELECT c.id, c.item_id FROM json_each(?) w JOIN items i ON i.id = w.value"
           " JOIN chunks c ON c.item_id = i.id WHERE 1")
    values: list[str | float] = [json.dumps(wanted)]
    for column, allowed in (("source", filters.sources), ("kind", filters.kinds)):
        if allowed is not None:
            sql += f" AND i.{column} IN (SELECT value FROM json_each(?))"
            values.append(json.dumps(sorted(allowed)))
    for comparison, moment in ((">=", filters.after), ("<", filters.before)):
        if moment is not None:
            sql += f" AND i.updated_at {comparison} ?"
            values.append(moment.timestamp())
    return [Hit(id, item, 0.0) for id, item in db.execute(sql + " ORDER BY w.key, c.ord", values)]


def _first_per_item(hits: Sequence[Hit]) -> list[Hit]:
    first: dict[str, Hit] = {}
    for hit in hits:
        first.setdefault(hit.item_id, hit)
    return list(first.values())


def _best_chunks(item_ids: Sequence[str], chunks: Sequence[Chunk]) -> list[Chunk]:
    """The earliest of `chunks` for each item."""
    best: dict[str, Chunk] = {}
    for chunk in chunks:
        best.setdefault(chunk.item_id, chunk)
    return [best[id] for id in item_ids if id in best]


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
