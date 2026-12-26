import sqlite3
from datetime import UTC, datetime

import pytest

from indexer.models import Caller, Chunk, Filters, Hit, Item, Scope
from indexer.rank import SearchConfig, SearchPipeline, fuse

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def scope(*containers):
    return Scope(Caller("p1"), frozenset(containers), 1)


class FakeStore:
    """chunks: {chunk id: (item id, container, text)}"""

    def __init__(self, chunks):
        self.rows = chunks
        self.revoked: set[str] = set()
        self.connections: list[sqlite3.Connection] = []

    def read(self):
        self.connections.append(sqlite3.connect(":memory:"))
        return self.connections[-1]

    def chunks(self, scope, ids):
        return {i: Chunk(i, self.rows[i][0], self.rows[i][1], i, 0, f"title {self.rows[i][0]}", self.rows[i][2])
                for i in ids if i in self.rows and self.rows[i][1] in scope.containers}

    def items(self, scope, ids):
        return {item: Item(item, "slack", container, "message", item, "", NOW, NOW)
                for item, container, _ in self.rows.values() if item in ids and container in scope.containers}

    def recheck(self, scope, item_ids):
        return {i for i in item_ids if i in self.items(scope, item_ids)} - self.revoked


class FakeIndex:
    """Returns fixed hits, whether or not the scope allows them, like an index with a bug."""

    def __init__(self, store, scores, error=None):
        self.hits = [Hit(i, store.rows[i][0], s) for i, s in scores.items()]
        self.error = error
        self.calls = []

    def search(self, db, scope, query, limit, filters=Filters()):
        self.calls.append((query, limit, filters))
        if self.error:
            raise self.error
        return self.hits[:limit]


class FakeReranker:
    name = "fake"

    def __init__(self, score=lambda text: 0.0, error=None):
        self.score, self.error, self.seen = score, error, []

    def scores(self, query, texts):
        self.seen += texts
        if self.error:
            raise self.error
        return [self.score(text) for text in texts]


def make_store(count=6, container="a"):
    return FakeStore({i: (f"i{i}", container, f"text {i}") for i in range(1, count + 1)})


def order(response):
    return [result.item.id for result in response.results]


def hits(**scores):
    return [Hit(int(key[1:]), f"i{key[1:]}", score) for key, score in scores.items()]


# Fusion

def test_rrf_maths():
    fused = fuse(hits(c1=9.0, c2=5.0), hits(c2=0.9, c3=0.8), SearchConfig(fusion="rrf", rrf_k=60))
    assert [h.chunk_id for h in fused] == [2, 1, 3]
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61)
    assert fused[1].score == pytest.approx(1 / 61)
    assert fused[2].score == pytest.approx(1 / 62)


def test_weighted_maths_uses_theoretical_minimums():
    # BM25 is scaled from 0 and cosine from -1 to the best score in each list.
    config = SearchConfig(fusion="weighted", dense_weight=0.8)
    fused = {h.chunk_id: h.score for h in fuse(hits(c1=10.0, c2=5.0), hits(c2=0.5, c3=0.2), config)}
    assert fused == pytest.approx({1: 0.2, 2: 0.2 * 0.5 + 0.8, 3: 0.8 * 1.2 / 1.5})


def test_weighted_extremes_keep_one_ranking():
    lexical, dense = hits(c1=2.0, c2=1.0), hits(c2=0.9, c1=0.1)
    assert fuse(lexical, dense, SearchConfig(fusion="weighted", dense_weight=0.0))[0].chunk_id == 1
    assert fuse(lexical, dense, SearchConfig(fusion="weighted", dense_weight=1.0))[0].chunk_id == 2


@pytest.mark.parametrize("fusion", ["rrf", "weighted"])
def test_fusion_handles_empty_zero_and_tied_lists(fusion):
    config = SearchConfig(fusion=fusion)
    assert fuse([], [], config) == []
    assert [h.chunk_id for h in fuse(hits(c2=0.0, c1=0.0), [], config)][:1]
    assert [h.chunk_id for h in fuse([], hits(c1=-1.0), config)] == [1]


@pytest.mark.parametrize("bad", [dict(fusion="magic"), dict(dense_weight=1.5), dict(per_item=0),
                                 dict(candidates=0), dict(rrf_k=-1), dict(rerank_depth=0)])
def test_bad_config_is_rejected(bad):
    with pytest.raises(ValueError):
        SearchConfig(**bad)


# Pipeline

def test_lexical_only_names_the_missing_parts():
    store = make_store()
    response = SearchPipeline(store, FakeIndex(store, {2: 5.0, 1: 3.0})).search(scope("a"), "q", 10)
    assert order(response) == ["i2", "i1"]
    assert response.results[0].passages[0].text == "text 2"
    assert response.used == ("lexical",)
    assert response.degraded == {"dense": "not configured", "rerank": "not configured"}


def test_dense_results_are_fused():
    store = make_store()
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 5.0, 2: 4.0}), FakeIndex(store, {2: 0.9, 3: 0.8}))
    response = pipeline.search(scope("a"), "q", 10)
    assert order(response) == ["i2", "i1", "i3"]
    assert response.used == ("lexical", "dense")


def test_embedder_runs_before_the_snapshot_opens():
    store = make_store()

    class Embedder:
        name, dim = "e", 2

        def query(self, text):
            assert not store.connections
            return [1.0, 0.0]

    class Vectors(FakeIndex):
        def search_vector(self, db, scope, vector, model, limit, filters):
            assert (vector, model) == ([1.0, 0.0], "e")
            return self.hits

    pipeline = SearchPipeline(store, FakeIndex(store, {1: 5.0}), Vectors(store, {3: 0.8}), Embedder())
    assert set(order(pipeline.search(scope("a"), "q", 10))) == {"i1", "i3"}


@pytest.mark.parametrize("broken", ["dense", "embedder", "rerank"])
def test_failures_degrade_and_are_named_without_details(broken):
    store = make_store()
    boom = RuntimeError("secret text and key sk-123")

    class Embedder:
        name, dim = "e", 2

        def query(self, text):
            raise boom

    dense = FakeIndex(store, {3: 0.9}, error=boom if broken == "dense" else None)
    dense.search_vector = lambda *a: dense.hits
    pipeline = SearchPipeline(
        store, FakeIndex(store, {1: 5.0, 2: 4.0}), dense,
        Embedder() if broken == "embedder" else None,
        FakeReranker(error=boom if broken == "rerank" else None))
    response = pipeline.search(scope("a"), "q", 10)
    assert {"i1", "i2"} <= set(order(response))
    part = "rerank" if broken == "rerank" else "dense"
    assert response.degraded == {part: "failed"}
    assert part not in response.used
    assert "secret" not in repr(response) and "sk-123" not in repr(response)


@pytest.mark.parametrize("output", [[1.0], [float("nan")] * 3, ["x"] * 3, None])
def test_malformed_reranker_output_keeps_the_fused_order(output):
    store = make_store(3)
    reranker = FakeReranker()
    reranker.scores = lambda query, texts: output
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 3.0, 2: 2.0, 3: 1.0}), reranker=reranker)
    response = pipeline.search(scope("a"), "q", 10)
    assert order(response) == ["i1", "i2", "i3"]
    assert response.degraded["rerank"] == "failed"


def test_partly_embedded_scope_is_named():
    store = make_store()
    dense = FakeIndex(store, {1: 0.9})
    dense.incomplete = lambda db, scope: True
    response = SearchPipeline(store, FakeIndex(store, {1: 5.0}), dense).search(scope("a"), "q", 5)
    assert response.used == ("lexical", "dense")
    assert response.degraded["dense"] == "incomplete"


def test_reranker_orders_the_top_and_leaves_the_rest_behind():
    store = make_store(4)
    reranker = FakeReranker(score=lambda text: 1.0 if text.endswith("2") else 0.0)
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 9.0, 2: 8.0, 3: 7.0, 4: 6.0}), reranker=reranker,
                              config=SearchConfig(rerank_depth=2))
    assert order(pipeline.search(scope("a"), "q", 10)) == ["i2", "i1", "i3", "i4"]
    assert reranker.seen == ["title i1\ntext 1", "title i2\ntext 2"]


def test_at_most_n_passages_per_item():
    store = FakeStore({i: ("long" if i <= 5 else f"i{i}", "a", f"t{i}") for i in range(1, 9)})
    index = FakeIndex(store, {i: 10.0 - i for i in range(1, 9)})
    response = SearchPipeline(store, index, config=SearchConfig(per_item=2)).search(scope("a"), "q", 3)
    assert order(response) == ["long", "i6", "i7"]
    assert [p.chunk_id for p in response.results[0].passages] == [1, 2]


def test_limit_and_filters_are_passed_on():
    store = make_store()
    index = FakeIndex(store, {i: 9.0 - i for i in range(1, 7)})
    wanted = Filters(kinds=frozenset({"message"}))
    response = SearchPipeline(store, index).search(scope("a"), "q", 2, wanted)
    assert len(response.results) == 2
    assert index.calls[0][2] == wanted


# Access

def test_an_index_that_leaks_cannot_reach_results_reranker_or_ranking():
    rows = {1: ("i1", "a", "open one"), 2: ("i2", "secret", "hidden"), 3: ("i3", "a", "open three")}
    reranker = FakeReranker(score=len)
    config = SearchConfig(fusion="weighted")
    responses = []
    for scores in ({2: 99.0, 1: 5.0, 3: 4.0}, {1: 5.0, 3: 4.0}):
        store = FakeStore(rows)
        dense = FakeIndex(store, {i: s / 100 for i, s in scores.items()})
        pipeline = SearchPipeline(store, FakeIndex(store, scores), dense, reranker=reranker, config=config)
        responses.append(pipeline.search(scope("a"), "q", 10))
    assert responses[0] == responses[1]
    assert not any("hidden" in text for text in reranker.seen)


def test_a_hit_naming_the_wrong_item_is_dropped():
    store = make_store()
    index = FakeIndex(store, {1: 5.0})
    index.hits = [Hit(1, "someone-elses-item", 5.0)]
    assert SearchPipeline(store, index).search(scope("a"), "q", 5).results == ()


def test_access_removed_before_reranking_never_reaches_the_model():
    store = make_store(3)
    store.revoked = {"i1"}
    reranker = FakeReranker()
    response = SearchPipeline(store, FakeIndex(store, {1: 3.0, 2: 2.0}), reranker=reranker).search(
        scope("a"), "q", 5)
    assert order(response) == ["i2"]
    assert reranker.seen == ["title i2\ntext 2"]


def test_access_removed_while_reranking_is_caught_and_the_page_is_refilled():
    store = make_store(3)

    class Slow(FakeReranker):
        def scores(self, query, texts):
            store.revoked = {"i1"}
            return super().scores(query, texts)

    pipeline = SearchPipeline(store, FakeIndex(store, {1: 3.0, 2: 2.0, 3: 1.0}), reranker=Slow())
    assert order(pipeline.search(scope("a"), "q", 2)) == ["i2", "i3"]


def test_empty_scope_runs_nothing():
    store = make_store()
    index = FakeIndex(store, {1: 5.0})
    reranker = FakeReranker()
    response = SearchPipeline(store, index, index, reranker=reranker).search(scope(), "q", 5)
    assert response.results == () and not index.calls and not reranker.seen


def test_responses_carry_no_scores():
    store = make_store()
    response = SearchPipeline(store, FakeIndex(store, {1: 123.456})).search(scope("a"), "q", 5)
    assert "score" not in repr(response) and "123.456" not in repr(response)


def test_connections_are_closed_even_on_failure():
    store = make_store()
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 5.0}, error=RuntimeError("lexical broke")))
    with pytest.raises(RuntimeError):       # keyword search is not optional
        pipeline.search(scope("a"), "q", 5)
    with pytest.raises(sqlite3.ProgrammingError):
        store.connections[0].execute("SELECT 1")
