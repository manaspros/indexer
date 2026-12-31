import logging
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from indexer import lexical as lexical_module
from indexer import neighbours
from indexer.knowledge import extract_refs
from indexer.lexical import ScopedBM25
from indexer.models import (
    Acl,
    Caller,
    Chunk,
    Container,
    Filters,
    Grant,
    Hit,
    Hits,
    Item,
    Principal,
    Scope,
    SearchRequest,
    SyncBatch,
)
from indexer.rank import SearchConfig, SearchPipeline, fuse
from indexer.store import SqliteStore

NOW = datetime.now(UTC).replace(microsecond=0)


def scope(*containers):
    return Scope(Caller("p1"), frozenset(containers), 1)


def ask(*queries, **kwargs):
    return SearchRequest(queries or ("q",), **kwargs)


class FakeStore:
    """chunks: {chunk id: (item id, container, text)}, threads: {item id: thread id}"""

    def __init__(self, chunks, threads=None):
        self.rows = chunks
        self.threads = threads or {}
        self.revoked: set[str] = set()
        self.connections: list[sqlite3.Connection] = []

    def read(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, item_id, container_id)")
        db.executemany("INSERT INTO chunks VALUES (?,?,?)", [(i, r[0], r[1]) for i, r in self.rows.items()])
        self.connections.append(db)
        return db

    def snapshot(self):
        return closing(self.read())

    def chunks(self, scope, ids):
        return {i: Chunk(i, *self.rows[i][:2], i, 0, f"title {self.rows[i][0]}", self.rows[i][2])
                for i in ids if i in self.rows and self.rows[i][1] in scope.containers}

    def items(self, scope, ids):
        return {i: Item(i, "s", c, "message", "", "", NOW, NOW, thread_id=self.threads.get(i))
                for i, c, _ in self.rows.values() if i in ids and c in scope.containers}

    def find(self, scope, keys):
        return {}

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
        found = [h for h in self.hits if all(p in self.store.rows[h.chunk_id][2] for p in phrases)]
        return Hits(found[:limit])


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
        return Hits([hit for hit in self.hits if only is None or hit.chunk_id in only][:limit])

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
                                 dict(per_thread=0), dict(candidates=0), dict(rrf_k=-1),
                                 dict(rerank_depth=0), dict(neighbour_boost=-1)])
def test_bad_config_is_rejected(bad):
    with pytest.raises(ValueError):
        SearchConfig(**bad)


# Pipeline

def test_parts_that_are_off_are_not_called_degraded():
    store = make_store()
    page = SearchPipeline(store, FakeIndex(store, {2: 5.0, 1: 3.0})).search(scope("a"), ask())
    assert page.hits == [Hit(2, "i2", 1.0), Hit(1, "i1", 0.5)]
    assert page.candidates == 2
    assert page.exact_matches is None
    assert page.degraded == ()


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
    assert page.degraded == ("dense_incomplete",)


def test_reranker_orders_the_top_and_leaves_the_rest_behind():
    store = make_store(4)
    reranker = FakeReranker(score=lambda text: 1.0 if text.endswith("2") else 0.0)
    pipeline = SearchPipeline(store, FakeIndex(store, {1: 9.0, 2: 8.0, 3: 7.0, 4: 6.0}), reranker=reranker,
                              config=SearchConfig(rerank_depth=2))
    assert order(pipeline.search(scope("a"), ask())) == [2, 1, 3, 4]
    assert reranker.seen == ["title i1\ntext 1", "title i2\ntext 2"]


def long_and_short():
    """Five chunks of one item, which rank first, then three other items."""
    store = FakeStore({i: ("long" if i <= 5 else f"i{i}", "a", f"t{i}") for i in range(1, 9)})
    return store, FakeIndex(store, {i: 10.0 - i for i in range(1, 9)})


def test_different_items_come_first_and_at_most_n_chunks_per_item():
    pipeline = SearchPipeline(*long_and_short())
    page = pipeline.search(scope("a"), ask(limit=3))
    assert order(page) == [1, 6, 7]
    assert page.candidates == 8
    assert order(pipeline.search(scope("a"), ask(limit=20))) == [1, 6, 7, 8, 2]     # a short list fills up


def test_paging_reaches_an_items_second_chunk():
    pipeline = SearchPipeline(*long_and_short())
    assert order(pipeline.search(scope("a"), ask(limit=3, offset=3))) == [8, 2]


def test_a_search_within_one_item_still_gives_its_second_chunk():
    page = SearchPipeline(*long_and_short()).search(scope("a"), ask(within=frozenset({"long"})))
    assert order(page) == [1, 2]


def test_second_chunks_come_after_what_a_thread_has_too_much_of():
    items = {1: "m1", 2: "m1", 3: "m2", 4: "m3", 5: "other"}
    store = FakeStore({i: (item, "a", f"t{i}") for i, item in items.items()},
                      threads={"m1": "T", "m2": "T", "m3": "T"})
    index = FakeIndex(store, {i: 10.0 - i for i in items})
    pipeline = SearchPipeline(store, index, config=SearchConfig(per_thread=2))
    assert order(pipeline.search(scope("a"), ask())) == [1, 3, 5, 4, 2]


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


# Items named by id, key or URL, with the real store and keyword index

def issue(key, body="nothing here", container="open", at=NOW, **kw):
    return Item(f"linear:issue:{key}", "linear", container, kw.pop("kind", "issue"), kw.pop("title", "Title"),
                body, at, at, url=f"https://linear.app/acme/issue/{key}", properties={"key": key}, **kw)


def note(n, body, container="open", at=NOW, **kw):
    return Item(f"linear:comment:{n}", "linear", container, "comment", "Note", body, at, at, **kw)


@pytest.fixture
def world(tmp_path):
    """world(items, config) -> search(queries, exact, ...) as asha, who cannot read the container "hidden"."""
    stores = []

    def build(items, config=SearchConfig(), **parts):
        lexical = ScopedBM25()
        store = SqliteStore(tmp_path / f"{len(stores)}.db", indexes=[lexical], extract_refs=extract_refs)
        stores.append(store)
        asha = Principal("linear:user:asha", "linear", "user", "Asha")
        nobody = Acl("restricted", frozenset(), NOW)
        store.apply(SyncBatch(
            "linear", NOW, items=items, principals=[asha],
            containers=[Container("open", "linear", "team", "Open", Acl("members", frozenset(), NOW)),
                        Container("hidden", "linear", "team", "Hidden", nobody)]))
        scope = store.resolve_scope(Caller(store.person_of(asha.id), Grant(private=True)))
        assert scope.containers == {"open"}
        pipeline = SearchPipeline(store, lexical, config=config, **parts)

        def search(*queries, **kw):
            return pipeline.search(scope, SearchRequest(queries, **kw))

        search.store, search.pipeline = store, pipeline
        return search

    yield build
    for store in stores:
        store.close()


def names(page):
    return [hit.item_id.rsplit(":", 1)[1] for hit in page.hits]


@pytest.mark.parametrize("name", ["PAY-12", "pay-12", '"PAY-12"', "linear:issue:PAY-12",
                                  "https://linear.app/acme/issue/PAY-12/some-title"])
def test_an_exact_term_finds_the_item_it_names_and_those_that_mention_it(world, name):
    search = world([issue("PAY-12"), issue("PAY-13"), note(1, "see PAY-12 PAY-12"), note(2, "other")])
    page = search(exact=(name,))
    assert names(page)[0] == "PAY-12"
    assert page.exact_matches == page.candidates == len(page.hits)
    if name.strip('"').upper() == "PAY-12":
        assert names(page) == ["PAY-12", "1"]


def test_items_named_in_queries_come_first_in_the_order_named(world):
    search = world([issue("PAY-12"), issue("PAY-13"), issue("PAY-14"), note(1, "PAY-13 or PAY-12 or status")])
    page = search("status of PAY-13 or https://linear.app/acme/issue/PAY-12?")
    assert names(page) == ["PAY-13", "PAY-12", "1"]
    assert names(search("PAY-14", "status PAY-12"))[:2] == ["PAY-14", "PAY-12"]
    page = search("PAY-12")
    assert (names(page), page.candidates, page.exact_matches) == (["PAY-12", "1"], 2, None)


def test_a_phrase_that_contains_a_key_is_still_a_phrase(world):
    search = world([issue("PAY-12"), note(1, "this fixes PAY-12 today")])
    page = search(exact=("fixes PAY-12",))
    assert (names(page), page.exact_matches) == (["1"], 1)


QUOTED = [f"is the {quoted} project late" for quoted in (
    '"blue red"', "“blue red”", '"blue red”', '"blue red', "blue red”", '“"blue" red”', '"“blue red”"',
    "«blue red»", '"blue" "red"')]


@pytest.mark.parametrize("boost", [0.0, 0.5])
@pytest.mark.parametrize("query", QUOTED)
def test_quotes_in_a_query_never_filter(world, query, boost):
    search = world([note(1, "blue then red"), note(2, "a late project"), note(3, "blue red"),
                    note(4, "other")], SearchConfig(phrase_boost=boost))
    plain = search("is the blue red project late")
    page = search(query)
    assert sorted(names(page)) == sorted(names(plain)) == ["1", "2", "3"]
    assert (page.candidates, page.exact_matches, page.exact_complete) == (3, None, True)
    if not boost:
        assert page.hits == plain.hits


def test_words_side_by_side_in_the_query_count_more_where_they_are_side_by_side(world):
    items = [note(1, "rota for billing and other billing"), note(2, "a new billing rota and more words")]
    plain, search = world(items, SearchConfig(neighbour_boost=0)), world(items)
    assert names(plain("billing rota")) == ["1", "2"]
    page = search("billing rota")
    assert (names(page), page.candidates, page.exact_matches) == (["2", "1"], 2, None)
    assert names(search("rota billing")) == ["1", "2"]                      # the order of the words matters
    assert names(search("Billing the rotas")) == ["2", "1"]                 # their form does not
    assert names(search("billing", "rota")) == names(plain("billing", "rota"))


def test_neighbours_only_reorder_and_pages_join_up(world):
    items = [note(n, f"{'billing rota' if n % 3 else 'rota billing'} {'word ' * n}") for n in range(1, 25)]
    plain, search = (world(items, SearchConfig(neighbour_boost=boost)) for boost in (0, 0.5))
    whole = search("late billing rota", limit=50)
    assert names(whole) != names(plain("late billing rota", limit=50))
    assert sorted(names(whole)) == sorted(names(plain("late billing rota", limit=50)))
    pages = [search("late billing rota", limit=5, offset=start) for start in range(0, 25, 5)]
    assert [hit for page in pages for hit in page.hits] == whole.hits


def test_neighbours_in_a_title_count(world):
    items = [issue(1, "rota", title="Billing late"), issue(2, "nothing here and more", title="Billing rota")]
    plain, search = world(items, SearchConfig(neighbour_boost=0)), world(items)
    assert names(plain("billing rota")) == ["1", "2"]
    assert names(search("billing rota")) == ["2", "1"]


@pytest.mark.parametrize("query, start_alike, same", [
    ("部署 失败", "部门 失去", "部署 失败"),      # each stretch starts with the same character
    ("การ ประชุม", "กิน ปลา", "การ ประชุม"),
])
def test_scripts_without_spaces_need_the_same_stretch(world, query, start_alike, same):
    swapped = " ".join(reversed(start_alike.split()))
    items = [note(1, swapped), note(2, f"{start_alike} x")]
    plain, search = world(items, SearchConfig(neighbour_boost=0)), world(items)
    assert names(plain(query)) == names(search(query)) == ["1", "2"]
    swapped = " ".join(reversed(same.split()))
    assert names(world([note(1, swapped), note(2, f"{same} x")])(query)) == ["2", "1"]


def test_neighbours_leave_exact_terms_alone(world):
    items = [note(1, "rota, billing, rota, billing late"), note(2, "billing rota and some other words"),
             note(3, "billing rota without the third")]
    plain, search = (world(items, SearchConfig(neighbour_boost=boost)) for boost in (0, 0.5))
    assert plain(exact=("rota", "billing")) == search(exact=("rota", "billing"))
    # With a query as well, the terms still decide what is found, and only the query's ranking moves.
    before, after = (s("billing rota", exact=("billing", "rota", "late")) for s in (plain, search))
    assert names(before) == names(after) == ["1"]
    before, after = (s("billing rota", exact=("billing", "rota")) for s in (plain, search))
    assert (before.candidates, before.exact_matches) == (after.candidates, after.exact_matches) == (3, 3)
    # The query's ranking gets the boost, not the ranking for the terms, which comes before it.
    items = [note(1, "rota rota"), note(2, "rota rota long"), note(3, "rota, a plan that is not very green")]
    assert names(world(items)("green plan", exact=("rota",))) == ["3", "1", "2"]


def test_neighbours_count_for_the_query_when_exact_terms_are_given(world):
    items = [note(1, "rota plan green"), note(2, "rota green plan again"),
             note(3, "rota plan then green green green and some more words")]
    plain, search = (world(items, SearchConfig(neighbour_boost=boost)) for boost in (0, 0.5))
    assert names(plain("green plan", exact=("rota",)))[0] == "1"
    assert names(search("green plan", exact=("rota",)))[0] == "2"


def boosted(queries, texts, scores, **config):
    """The chunks of each query's ranking after the boost. scores: one {chunk: score} per query."""
    chunks = {i: Chunk(i, f"i{i}", "a", 0, 0, "", text) for i, text in texts.items()}
    pipeline = SearchPipeline(FakeStore({}), None, config=SearchConfig(**config))
    rankings = [[Hit(i, f"i{i}", score) for i, score in ranking.items()] for ranking in scores]
    found = pipeline._boost_neighbours(queries, rankings, chunks)
    return [[(hit.chunk_id, hit.score) for hit in hits] for hits in found]


def test_each_query_uses_its_own_neighbours():
    texts = {1: "nothing", 2: "billing rota", 3: "late plan"}
    scores = {1: 2.0, 2: 1.9, 3: 1.8}
    assert boosted(["billing rota", "late plan", "word"], texts, [scores] * 3) == [
        [(2, 1.9 * 1.5), (1, 2.0), (3, 1.8)], [(3, 1.8 * 1.5), (1, 2.0), (2, 1.9)], list(scores.items())]


def test_equal_scores_keep_the_order_of_keyword_search():
    texts = {9: "billing rota", 3: "x", 7: "billing rota", 1: "x"}
    assert [i for i, _ in boosted(["billing rota"], texts, [dict.fromkeys(texts, 1.0)])[0]] == [9, 7, 3, 1]


def test_the_best_of_every_query_is_read_before_the_work_runs_out(monkeypatch):
    texts = {i: f"billing rota late plan number{i}" for i in range(1, 9)}
    rankings = [dict.fromkeys(ids, 1.0) for ids in ((1, 2, 3, 4), (5, 6, 7, 8))]
    monkeypatch.setattr(neighbours, "MAX_WORK", 12)
    for found in boosted(["billing rota", "late plan"], texts, rankings):
        assert found[0][1] == 1.5 and found[-1][1] == 1.0


def test_each_text_is_split_once_and_only_up_to_a_fixed_amount_of_work(monkeypatch):
    texts = {i: f"billing rota /srv/{i}/a-long-path-that-no-cache-would-keep" for i in range(1, 9)}
    seen = []
    words = neighbours.Splitter.words
    monkeypatch.setattr(neighbours.Splitter, "words",
                        lambda self, text: seen.append(text) or words(self, text))
    queries = ["billing rota", "rota billing", "late billing rota"]
    everything = boosted(queries, texts, [dict.fromkeys(texts, 1.0)] * 3)
    assert len(seen) == len(texts) + len(queries)
    assert all(score == 1.5 for _, score in everything[0])
    monkeypatch.setattr(neighbours, "MAX_WORK", 12)
    for _ in range(2):      # the second time every short stretch is cached, and nothing changes
        first, second, third = boosted(queries, texts, [dict.fromkeys(texts, 1.0)] * 3)
        assert [score for _, score in first] == [1.5] * 3 + [1.0] * 5       # the best ones first
        assert [score for _, score in third] == [1.25] * 3 + [1.0] * 5


@pytest.mark.parametrize("text", ["\ufdfa" * 1400, "\ufdfa " * 700, "a,b,c,d,e," * 140, "\u3316" * 1400,
                                  "/srv/app-{n}/mod_{n}/File{n}.py:{n}-0a1b2c3d4e5f " * 25, "a\u0301" * 700])
def test_odd_text_cannot_slow_a_search_down(text):
    texts = {i: text.replace("{n}", f"{i:06x}") + f" {i}" for i in range(600)}
    began = time.process_time()
    boosted(["billing rota", "late plan", "a b"], texts, [dict.fromkeys(texts, 1.0)] * 3)
    assert time.process_time() - began < 1      # about 0.1 on an idle laptop


def test_neighbours_in_hidden_documents_change_nothing(world):
    seen = [note(1, "rota for billing and other billing"), note(2, "a new billing rota and more words"),
            note(3, "billing plan"), note(4, "late rota change, billing rota"),
            issue("PAY-12", "billing rota")]
    # More than the 200 candidates of a query, and better matches than every readable one.
    hidden = [note(n, "late billing rota change " * (n % 4 + 1), "hidden") for n in range(100, 350)]
    without, with_hidden = world(seen), world([*hidden[:125], *seen, *hidden[125:]])
    for queries in (("billing rota",), ("late billing rota change",), ("billing rota", "rota change"),
                    ("PAY-12 billing rota",)):
        for extra in ({}, {"exact": ("billing rota",)}, {"limit": 2, "offset": 1},
                      {"within": frozenset({"linear:comment:1", "linear:comment:2", "linear:comment:100"})}):
            a, b = without(*queries, **extra), with_hidden(*queries, **extra)
            assert names(a) and (names(a), a.candidates, a.exact_matches, a.exact_complete) == (
                names(b), b.candidates, b.exact_matches, b.exact_complete)


@pytest.mark.parametrize("quotes", ['""', "“”"])
def test_a_boost_lifts_chunks_that_hold_the_whole_phrase(world, quotes):
    items = [note(1, "red red blue blue"), note(2, "blue red and many more words than the first note has")]
    query = f"{quotes[0]}Blue red{quotes[1]} blue"
    assert names(world(items, SearchConfig(neighbour_boost=0))(query)) == ["1", "2"]
    assert names(world(items, SearchConfig(neighbour_boost=0, phrase_boost=0.5))(query)) == ["2", "1"]


@pytest.mark.parametrize("boost", [0.0, 0.5])
def test_a_hidden_phrase_in_a_query_behaves_like_a_made_up_one(world, boost):
    seen = [note(n, body) for n, body in enumerate(["zebra plan", "falcon then zebra", "plan"])]
    config = SearchConfig(phrase_boost=boost)
    for query in ('the "zebra falcon" plan', "the “zebra falcon” plan"):
        pages = [world(seen + hidden, config)(query)
                 for hidden in ([], [note(9, "zebra falcon", "hidden"), note(8, "plan", "hidden")])]
        assert names(pages[0]) == names(pages[1])
        assert len({(p.candidates, p.exact_matches, p.exact_complete) for p in pages}) == 1


def test_typographic_quotes_in_an_exact_term_cannot_end_the_phrase(world):
    search = world([note(1, "say blue red now"), note(2, "blue")])
    assert names(search(exact=("say “blue” red",))) == ["1"]


def test_every_exact_term_must_match_a_named_item_too(world):
    search = world([issue("PAY-12", "checkout is slow"), issue("PAY-13", "refunds"),
                    note(1, "checkout, see PAY-12"), note(2, "see PAY-12"), note(3, "checkout")])
    page = search(exact=("PAY-12", "checkout"))
    assert (names(page), page.exact_matches) == (["PAY-12", "1"], 2)
    assert names(search(exact=("PAY-12", "refunds"))) == []
    assert search(exact=("PAY-12", "PAY-13")).exact_matches == 0
    # A query that names an item cannot get it past an exact term.
    assert set(names(search("PAY-13", exact=("checkout",)))) == {"PAY-12", "1", "3"}


def test_a_named_item_shows_its_best_chunk_or_else_its_first(world):
    long = "\n\n".join(f"Part {i}. " + f"filler{i} " * 150 for i in range(6)) + "\n\nthe zebra answer"
    search = world([issue("PAY-12", long), note(1, "zebra zebra")])
    first, best = search("PAY-12").hits[0], search("PAY-12 zebra").hits[0]
    assert first.item_id == best.item_id == "linear:issue:PAY-12"
    assert first.chunk_id < best.chunk_id
    page = search(exact=("PAY-12",))
    assert page.exact_matches == page.candidates > 2      # every chunk belongs to the named item
    assert len(page.hits) == 2                            # per_item still applies


def test_filters_and_within_apply_to_named_items(world):
    old = NOW - timedelta(days=9)
    search = world([issue("PAY-12", at=old), note(1, "PAY-12")])
    for kw in ({"filters": Filters(kinds=frozenset({"comment"}))},
               {"within": frozenset({"linear:comment:1"})},
               {"filters": Filters(after=old + timedelta(seconds=1))}):
        for page in (search("PAY-12", **kw), search(exact=("PAY-12",), **kw)):
            assert (names(page), page.candidates) == (["1"], 1)
            assert page.exact_matches in (None, 1)
    for filters in (Filters(before=old), Filters(sources=frozenset({"slack"})), Filters(kinds=frozenset())):
        page = search(exact=("PAY-12",), filters=filters)
        assert (page.hits, page.candidates, page.exact_matches) == ([], 0, 0)
    kept = Filters(sources=frozenset({"linear"}), kinds=frozenset({"issue"}), after=old, before=NOW)
    page = search(exact=("PAY-12",), filters=kept, within=frozenset({"linear:issue:PAY-12"}))
    assert (names(page), page.exact_matches) == (["PAY-12"], 1)


def test_pages_with_named_items_join_up(world):
    search = world([issue("PAY-12"), issue("PAY-13"), *(note(n, "PAY-12 again") for n in range(5))])
    whole = search("PAY-12 PAY-13", limit=50)
    assert names(whole)[:2] == ["PAY-12", "PAY-13"] and len(whole.hits) == 7
    pages = [search("PAY-12 PAY-13", limit=2, offset=n) for n in range(0, 8, 2)]
    assert [hit for page in pages for hit in page.hits] == whole.hits


def test_a_hidden_key_behaves_like_a_made_up_one(world):
    items = [issue("PAY-12"), note(1, "blocked by PAY-66 and PAY-77"), note(2, "status")]
    secret = [issue("PAY-66", "secret", "hidden"), note(3, "PAY-66 PAY-12 secret", "hidden")]
    with_secret, without = world([*items, *secret]), world(items)
    forms = ["{}", "status of {}", "linear:issue:{}", "https://linear.app/acme/issue/{}", "PAY-12 {}"]

    def answers(search, key):
        pages = [search(*queries, exact=exact, within=within) for form in forms
                 for text in [form.format(key)]
                 for queries, exact in (((text,), ()), ((), (text,)), (("PAY-12",), (text,)),
                                        ((text,), ("PAY-12",)), ((), ("PAY-12", text)))
                 for within in (None, frozenset({"linear:issue:PAY-66", "linear:comment:1"}))]
        return [(names(page), page.candidates, page.exact_matches) for page in pages]

    assert answers(with_secret, "PAY-66") == answers(with_secret, "PAY-77") == answers(without, "PAY-66")


@pytest.mark.parametrize("queries, exact, count", [
    ((), ("red blue",), 1),
    ((), ("PAY-12", "red blue"), 0),            # the lookup that joins a named item with the other term
    (("red blue",), ("red blue",), 1),
])
def test_an_unfinished_phrase_check_is_reported_from_readable_chunks_only(
        world, monkeypatch, queries, exact, count):
    monkeypatch.setattr(lexical_module, "MAX_PHRASE_CHECKS", 10)
    items = [issue("PAY-12"), note("yes", "red blue")]
    noise = [note(f"n{n}", "blue red red") for n in range(20)]          # both words, never the phrase
    hidden = [note(f"h{n}", text, "hidden") for n, text in enumerate(["blue red red", "red blue"] * 20)]

    def answer(rows):
        page = world(rows)(*queries, exact=exact)
        return names(page), page.candidates, page.exact_matches, page.exact_complete    # chunk ids differ

    assert answer(items)[2:] == (count, True)
    assert answer(items + hidden) == answer(items)
    assert answer(items + noise)[3] is False
    assert answer(items + noise + hidden) == answer(items + noise)


def test_queries_are_always_complete(world, monkeypatch):
    monkeypatch.setattr(lexical_module, "MAX_PHRASE_CHECKS", 10)
    search = world([issue("PAY-12"), *(note(n, "blue red") for n in range(20))])
    assert all(search(query).exact_complete for query in ("red blue", '"red blue"', "“red blue”", "PAY-12"))


@pytest.mark.parametrize("incomplete", range(4))
def test_any_unfinished_lookup_makes_the_page_incomplete(world, incomplete):
    """Exact terms together, then "checkout" alone for the named item, then each query."""
    search = world([issue("PAY-12", "checkout"), note(1, "PAY-12 checkout")])
    index = search.pipeline.lexical
    real, calls = index.search, []

    def counted(*args):
        hits = real(*args)
        hits.complete = len(calls) != incomplete
        calls.append(args[2])
        return hits

    index.search = counted
    page = search("one", "two", exact=("PAY-12", "checkout"))
    assert calls == ['"PAY-12" "checkout"', '"checkout"', "one", "two"]
    assert (page.exact_matches, page.exact_complete) == (2, False)


def test_access_to_a_named_item_is_rechecked(world):
    search = world([issue("PAY-12"), note(1, "PAY-12")])
    store = search.store
    real = store.recheck
    store.recheck = lambda scope, ids: real(scope, ids) - {"linear:issue:PAY-12"}
    page = search("PAY-12", exact=("PAY-12",))
    assert (names(page), page.candidates, page.exact_matches) == (["1"], 1, 1)


def test_named_items_can_be_switched_off(world):
    items = [issue("PAY-12"), note(1, "PAY-12")]
    page = world(items, SearchConfig(named_items=False))("PAY-12", exact=("PAY-12",))
    assert (names(page), page.exact_matches) == (["1"], 1)


def test_a_reranker_cannot_move_a_named_item_down(world):
    search = world([issue("PAY-12"), note(1, "PAY-12 best")],
                   reranker=FakeReranker(lambda text: float("best" in text)))
    assert names(search("PAY-12")) == ["PAY-12", "1"]


# Long threads

def thread_store():
    """Items 1 to 6 are one thread, whose root is item 1. Items 7 to 9 stand alone."""
    return FakeStore({i: (f"i{i}", "a", f"text {i}") for i in range(1, 10)},
                     {f"i{i}": "i1" for i in range(2, 7)})


def test_a_long_thread_leaves_room_and_its_rest_comes_last():
    store = thread_store()
    index = FakeIndex(store, {i: 10.0 - i for i in range(1, 10)})
    pipeline = SearchPipeline(store, index)
    page = pipeline.search(scope("a"), ask())
    assert order(page) == [1, 2, 3, 7, 8, 9, 4, 5, 6]
    assert [hit.score for hit in page.hits] == [1 / n for n in range(1, 10)]
    paged = [hit for n in range(0, 10, 2) for hit in pipeline.search(scope("a"), ask(limit=2, offset=n)).hits]
    assert paged == page.hits
    assert page.candidates == 9


@pytest.mark.parametrize("limit, expected", [(1, [1, 7, 8, 9, 2, 3, 4, 5, 6]), (None, list(range(1, 10)))])
def test_the_thread_limit_is_a_setting(limit, expected):
    store = thread_store()
    index = FakeIndex(store, {i: 10.0 - i for i in range(1, 10)})
    config = SearchConfig(per_thread=limit)
    assert order(SearchPipeline(store, index, config=config).search(scope("a"), ask())) == expected


def test_an_issue_and_its_comments_are_one_thread_and_named_items_stay_first(world):
    root = "linear:issue:PAY-12"
    items = [issue("PAY-12", "zebra"), *(note(n, "zebra zebra", thread_id=root) for n in range(4)),
             note(9, "a longer text that mentions one zebra")]
    search = world(items, SearchConfig(per_thread=2))
    found = names(search("PAY-12 zebra"))
    assert (found[0], found[2], len(found)) == ("PAY-12", "9", 6)
    named = names(search("linear:comment:3", "linear:comment:1", "linear:comment:0"))
    assert named[:3] == ["3", "1", "0"]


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
