import logging
import re
import sqlite3

import pytest

from indexer.models import Caller, Chunk, Filters, Hit, Scope, SearchRequest
from indexer.rank import SearchConfig, SearchPipeline, fuse


def scope(*containers):
    return Scope(Caller("p1"), frozenset(containers), 1)


def ask(*queries, **kwargs):
    return SearchRequest(queries or ("q",), **kwargs)


class FakeStore:
    """chunks: {chunk id: (item id, container, text)}"""

    def __init__(self, chunks):
        self.rows = chunks
        self.revoked: set[str] = set()
        self.connections: list[sqlite3.Connection] = []

    def read(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, item_id, container_id)")
        db.executemany("INSERT INTO chunks VALUES (?,?,?)", [(i, r[0], r[1]) for i, r in self.rows.items()])
        self.connections.append(db)
        return db

    def chunks(self, scope, ids):
        return {i: Chunk(i, *self.rows[i][:2], i, 0, f"title {self.rows[i][0]}", self.rows[i][2])
                for i in ids if i in self.rows and self.rows[i][1] in scope.containers}

    def recheck(self, scope, item_ids):
        readable = {item for item, container, _ in self.rows.values() if container in scope.containers}
        return (set(item_ids) & readable) - self.revoked


class FakeIndex:
    """Returns fixed hits, whether or not the scope allows them, like an index with a bug."""

    def __init__(self, store, scores, error=None):
        self.store = store
        self.hits = [Hit(i, store.rows[i][0], s) for i, s in scores.items()]
        self.error = error
        self.calls = []

    def search(self, db, scope, query, limit, filters=Filters()):
        self.calls.append((query, limit, filters))
        if self.error:
            raise self.error
        phrases = re.findall('"([^"]+)"', query)
        return [h for h in self.hits if all(p in self.store.rows[h.chunk_id][2] for p in phrases)][:limit]


class FakeEmbedder:
    name, dim = "e", 2

    def __init__(self, error=None):
        self.error, self.seen = error, []

    def query(self, text):
        self.seen.append(text)
        if self.error:
            raise self.error
        return [1.0, 0.0]


class FakeDense(FakeIndex):
    def __init__(self, store, scores, error=None, waiting=False):
        super().__init__(store, scores, error)
        self.embedder = FakeEmbedder()
        self.waiting = waiting

    def search_vector(self, db, scope, vector, limit, filters=Filters(), only=None):
        self.calls.append((vector, limit, filters))
        if self.error:
            raise self.error
        return [hit for hit in self.hits if only is None or hit.chunk_id in only][:limit]

    def incomplete(self, db, scope):
        return self.waiting


class FakeReranker:
    name = "fake"

    def __init__(self, score=lambda text: 0.0, error=None):
        self.score, self.error, self.seen = score, error, []

    def scores(self, query, texts):
        self.seen += texts
        if self.error:
            raise self.error
        return [self.score(text) for text in texts]


def make_store(count=6):
    return FakeStore({i: (f"i{i}", "a", f"text {i}") for i in range(1, count + 1)})


def order(page):
    return [hit.chunk_id for hit in page.hits]


def hits(**scores):
    return [Hit(int(key[1:]), f"i{key[1:]}", score) for key, score in scores.items()]


# Fusion

def test_rrf_maths():
    fused = fuse([hits(c1=9.0, c2=5.0)], [hits(c2=0.9, c3=0.8)], SearchConfig(fusion="rrf", rrf_k=60))
    assert [h.chunk_id for h in fused] == [2, 1, 3]
    assert [h.score for h in fused] == pytest.approx([1 / 62 + 1 / 61, 1 / 61, 1 / 62])


def test_weighted_maths_uses_theoretical_minimums():
    # BM25 is scaled from 0 and cosine from -1, up to the best score in each list.
    config = SearchConfig(fusion="weighted", dense_weight=0.8)
    fused = {h.chunk_id: h.score for h in fuse([hits(c1=10.0, c2=5.0)], [hits(c2=0.5, c3=0.2)], config)}
    assert fused == pytest.approx({1: 0.2, 2: 0.2 * 0.5 + 0.8, 3: 0.8 * 1.2 / 1.5})


def test_weighted_balance_does_not_depend_on_the_number_of_queries():
    config = SearchConfig(fusion="weighted", dense_weight=0.5)
    fused = fuse([hits(c1=3.0), hits(c1=2.0)], [hits(c2=0.5), hits(c2=0.4)], config)
    assert [h.score for h in fused] == pytest.approx([0.5, 0.5])


def test_weighted_extremes_keep_one_ranking():
    lexical, dense = [hits(c1=2.0, c2=1.0)], [hits(c2=0.9, c1=0.1)]
    assert fuse(lexical, dense, SearchConfig(fusion="weighted", dense_weight=0.0))[0].chunk_id == 1
    assert fuse(lexical, dense, SearchConfig(fusion="weighted", dense_weight=1.0))[0].chunk_id == 2


@pytest.mark.parametrize("fusion", ["rrf", "weighted"])
def test_fusion_handles_empty_and_zero_scores(fusion):
    config = SearchConfig(fusion=fusion)
    assert fuse([], [], config) == fuse([[]], [[]], config) == []
    assert {h.chunk_id for h in fuse([hits(c2=0.0, c1=0.0)], [], config)} == {1, 2}
    assert [h.chunk_id for h in fuse([], [hits(c1=-1.0)], config)] == [1]


@pytest.mark.parametrize("bad", [dict(fusion="magic"), dict(dense_weight=1.5), dict(per_item=0),
                                 dict(candidates=0), dict(rrf_k=-1), dict(rerank_depth=0)])
def test_bad_config_is_rejected(bad):
    with pytest.raises(ValueError):
        SearchConfig(**bad)


# Pipeline

def test_lexical_only_names_the_missing_parts():
    store = make_store()
    page = SearchPipeline(store, FakeIndex(store, {2: 5.0, 1: 3.0})).search(scope("a"), ask())
    assert page.hits == [Hit(2, "i2", 1.0), Hit(1, "i1", 0.5)]
    assert page.candidates == 2
    assert page.exact_matches is None
    assert page.degraded == ("dense", "reranker")


def test_dense_results_are_fused():
    store = make_store()
    dense = FakeDense(store, {2: 0.9, 3: 0.8})
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 5.0, 2: 4.0}), dense, reranker=FakeReranker())
    page = pipeline.search(scope("a"), ask())
    assert order(page) == [2, 1, 3]
    assert page.degraded == ()


def test_every_query_adds_candidates():
    store = make_store()
    lexical = FakeIndex(store, {1: 5.0})
    dense = FakeDense(store, {2: 0.5})
    SearchPipeline(store, lexical, dense).search(scope("a"), ask("one", "two", " ", reason="on call"))
    assert [call[0] for call in lexical.calls] == ["one", "two"]
    assert dense.embedder.seen == ["one\non call", "two\non call"]     # the reason is for dense search only


@pytest.mark.parametrize("request_", [
    ask("a", "b", "c", "d"), ask(" "), SearchRequest(()), ask(exact=('"',)),
])
def test_bad_requests_are_rejected(request_):
    store = make_store()
    with pytest.raises(ValueError):
        SearchPipeline(store, FakeIndex(store, {})).search(scope("a"), request_)


def test_queries_are_embedded_before_the_snapshot_opens():
    store = make_store()

    class Embedder(FakeEmbedder):
        def query(self, text):
            assert not store.connections
            return super().query(text)

    dense = FakeDense(store, {3: 0.8})
    page = SearchPipeline(store, FakeIndex(store, {}), dense, Embedder()).search(scope("a"), ask())
    assert order(page) == [3]


def test_a_different_query_embedder_is_refused():
    store = make_store()
    other = FakeEmbedder()
    other.name = "other"
    with pytest.raises(ValueError):
        SearchPipeline(store, FakeIndex(store, {}), FakeDense(store, {}), other)


@pytest.mark.parametrize("broken", ["dense", "embedder", "reranker"])
def test_failures_degrade_and_never_log_details(broken, caplog):
    store = make_store()
    boom = RuntimeError("secret text and key sk-123")

    def failing(part):
        return boom if part == broken else None

    pipeline = SearchPipeline(
        store, FakeIndex(store, {1: 5.0, 2: 4.0}), FakeDense(store, {3: 0.9}, error=failing("dense")),
        FakeEmbedder(error=failing("embedder")), FakeReranker(error=failing("reranker")))
    with caplog.at_level(logging.DEBUG):
        page = pipeline.search(scope("a"), ask())
    assert {1, 2} <= set(order(page))
    assert page.degraded == (("reranker",) if broken == "reranker" else ("dense",))
    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text and "sk-123" not in caplog.text


@pytest.mark.parametrize("output", [[1.0], [float("nan")] * 3, ["x"] * 3, None])
def test_malformed_reranker_output_keeps_the_fused_order(output):
    store = make_store(3)
    reranker = FakeReranker()
    reranker.scores = lambda query, texts: output
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 3.0, 2: 2.0, 3: 1.0}), reranker=reranker)
    page = pipeline.search(scope("a"), ask())
    assert order(page) == [1, 2, 3]
    assert "reranker" in page.degraded


def test_partly_embedded_scope_is_named():
    store = make_store()
    dense = FakeDense(store, {1: 0.9}, waiting=True)
    page = SearchPipeline(store, FakeIndex(store, {1: 5.0}), dense).search(scope("a"), ask())
    assert page.degraded == ("dense_incomplete", "reranker")


def test_reranker_orders_the_top_and_leaves_the_rest_behind():
    store = make_store(4)
    reranker = FakeReranker(score=lambda text: 1.0 if text.endswith("2") else 0.0)
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 9.0, 2: 8.0, 3: 7.0, 4: 6.0}), reranker=reranker,
                              config=SearchConfig(rerank_depth=2))
    assert order(pipeline.search(scope("a"), ask())) == [2, 1, 3, 4]
    assert reranker.seen == ["title i1\ntext 1", "title i2\ntext 2"]


def test_at_most_n_chunks_per_item():
    store = FakeStore({i: ("long" if i <= 5 else f"i{i}", "a", f"t{i}") for i in range(1, 9)})
    index = FakeIndex(store, {i: 10.0 - i for i in range(1, 9)})
    page = SearchPipeline(store, index, config=SearchConfig(per_item=2)).search(scope("a"), ask(limit=3))
    assert order(page) == [1, 2, 6]
    assert page.candidates == 8


def test_pages_join_up_and_filters_are_passed_on():
    store = make_store()
    index = FakeIndex(store, {i: 9.0 - i for i in range(1, 7)})
    pipeline = SearchPipeline(store, index)
    wanted = Filters(kinds=frozenset({"message"}))
    pages = [pipeline.search(scope("a"), ask(limit=2, offset=offset, filters=wanted))
             for offset in (0, 2, 4, 6)]
    assert [order(page) for page in pages] == [[1, 2], [3, 4], [5, 6], []]
    assert {page.candidates for page in pages} == {6}
    assert pages[1].hits[0].score == pytest.approx(1 / 3)
    assert all(call[2] == wanted for call in index.calls)


# Exact terms and narrowing

def exact_store():
    texts = ("ENG-1 broke", "ENG-1 and ENG-2", "other")
    return FakeStore({i: (f"i{i}", "a", text) for i, text in enumerate(texts, 1)})


def test_exact_terms_are_required_and_counted():
    store = exact_store()
    lexical = FakeIndex(store, {3: 9.0, 1: 5.0, 2: 4.0})
    pipeline = SearchPipeline(store, lexical, FakeDense(store, {3: 0.9, 2: 0.8}))
    page = pipeline.search(scope("a"), ask(exact=("ENG-1",)))
    assert set(order(page)) == {1, 2}
    assert page.exact_matches == 2
    both = pipeline.search(scope("a"), ask(exact=("ENG-1", "ENG-2")))
    assert (order(both), both.exact_matches) == ([2], 1)
    none = pipeline.search(scope("a"), ask(exact=("ENG-404",)))
    assert (none.hits, none.exact_matches, none.candidates) == ([], 0, 0)


def test_quotes_in_an_exact_term_cannot_end_the_phrase():
    store = exact_store()
    lexical = FakeIndex(store, {})
    SearchPipeline(store, lexical).search(scope("a"), SearchRequest((), exact=('say "hi" now',)))
    assert lexical.calls[0][0] == '"say  hi  now"'


def test_exact_count_is_not_cut_at_the_candidate_limit():
    store = FakeStore({i: (f"i{i}", "a", "ENG-1") for i in range(1, 31)})
    lexical = FakeIndex(store, {i: 1.0 for i in range(1, 31)})
    pipeline = SearchPipeline(store, lexical, config=SearchConfig(candidates=5))
    assert pipeline.search(scope("a"), ask(exact=("ENG-1",))).exact_matches == 30


def test_within_keeps_to_earlier_results_even_below_the_candidate_limit():
    store = make_store()
    lexical = FakeIndex(store, {i: 9.0 - i for i in range(1, 7)})
    pipeline = SearchPipeline(store, lexical, FakeDense(store, {1: 0.9, 6: 0.1}),
                              config=SearchConfig(candidates=1))
    assert order(pipeline.search(scope("a"), ask(within=frozenset({"i6", "unknown"})))) == [6]
    assert pipeline.search(scope("a"), ask(within=frozenset())).hits == []


# Access

def test_an_index_that_leaks_cannot_reach_results_reranker_ranking_or_counts():
    rows = {1: ("i1", "a", "open one"), 2: ("i2", "secret", "hidden open"), 3: ("i3", "a", "open three")}
    reranker = FakeReranker(score=len)
    config = SearchConfig(fusion="weighted")
    pages = []
    for scores in ({2: 99.0, 1: 5.0, 3: 4.0}, {1: 5.0, 3: 4.0}):
        store = FakeStore(rows)
        dense = FakeDense(store, {i: s / 100 for i, s in scores.items()})
        pipeline = SearchPipeline(store, FakeIndex(store, scores), dense, reranker=reranker, config=config)
        pages.append([pipeline.search(scope("a"), request) for request in
                      (ask(), ask(exact=("open",)), ask(within=frozenset({"i1", "i2"})))])
    assert pages[0] == pages[1]
    assert not any("hidden" in text for text in reranker.seen)


def test_a_hit_naming_the_wrong_item_is_dropped():
    store = make_store()
    index = FakeIndex(store, {})
    index.hits = [Hit(1, "someone-elses-item", 5.0)]
    assert SearchPipeline(store, index).search(scope("a"), ask()).hits == []


def test_access_removed_before_reranking_never_reaches_the_model():
    store = make_store(3)
    store.revoked = {"i1"}
    reranker = FakeReranker()
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 3.0, 2: 2.0}), reranker=reranker)
    page = pipeline.search(scope("a"), ask())
    assert order(page) == [2]
    assert reranker.seen == ["title i2\ntext 2"]


def test_access_removed_while_reranking_is_caught_and_not_counted():
    store = make_store(3)

    class Slow(FakeReranker):
        def scores(self, query, texts):
            store.revoked = {"i1"}
            return super().scores(query, texts)

    pipeline = SearchPipeline(store, FakeIndex(store, {1: 3.0, 2: 2.0, 3: 1.0}), reranker=Slow())
    page = pipeline.search(scope("a"), ask(exact=("text",), limit=2))
    assert order(page) == [2, 3]
    assert (page.candidates, page.exact_matches) == (2, 2)


def test_an_empty_scope_reaches_no_model():
    store = make_store()
    dense, reranker = FakeDense(store, {1: 0.5}), FakeReranker()
    page = SearchPipeline(store, FakeIndex(store, {1: 5.0}), dense, reranker=reranker).search(scope(), ask())
    assert (page.hits, page.candidates) == ([], 0)
    assert not dense.embedder.seen and not reranker.seen


def test_connections_are_closed_even_on_failure():
    store = make_store()
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 5.0}, error=RuntimeError("lexical broke")))
    with pytest.raises(RuntimeError):       # keyword search is not optional
        pipeline.search(scope("a"), ask())
    with pytest.raises(sqlite3.ProgrammingError):
        store.connections[0].execute("SELECT 1")
