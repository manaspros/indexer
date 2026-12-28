"""Tests for the scoped BM25 index. The reference scorer here shares only the tokeniser with the product."""
from __future__ import annotations

import math
import random
import sqlite3
import time
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import pytest

from indexer import lexical
from indexer.lexical import ScopedBM25, stem, tokenize
from indexer.models import (
    Acl,
    Caller,
    Chunk,
    Container,
    Filters,
    Grant,
    Item,
    Principal,
    Scope,
    SyncBatch,
)
from indexer.store import SqliteStore

# --- tokenising ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("word", "want"), [pair.split(":") for pair in """
caresses:caress ponies:poni ties:ti cats:cat feed:feed agreed:agre plastered:plaster motoring:motor sing:sing
conflated:conflat troubled:troubl sized:size hopping:hop tanned:tan falling:fall hissing:hiss fizzed:fizz
failing:fail filing:file happy:happi sky:sky relational:relat conditional:condit rational:ration
digitizer:digit vietnamization:vietnam predication:predic operator:oper feudalism:feudal
decisiveness:decis hopefulness:hope callousness:callous sensitiviti:sensit sensibiliti:sensibl
triplicate:triplic formative:form formalize:formal electriciti:electr electrical:electr hopeful:hope
goodness:good revival:reviv allowance:allow inference:infer airliner:airlin gyroscopic:gyroscop
adjustable:adjust defensible:defens irritant:irrit replacement:replac adjustment:adjust dependent:depend
adoption:adopt communism:commun activate:activ effective:effect bowdlerize:bowdler probate:probat
rate:rate cease:ceas controll:control roll:roll is:is
""".split()])
def test_stem_matches_the_examples_in_porters_paper(word: str, want: str) -> None:
    assert stem(word) == want


@pytest.mark.parametrize(("text", "want"), [
    ("Deploying the Services", ["deploi", "the", "servic"]),
    ("this was AR and WA", ["this", "was", "ar", "and", "wa"]),
    ("getUserById", ["getuserbyid", "get", "user", "by", "id"]),
    ("HTTPServerError", ["httpservererror", "http", "server", "error"]),
    ("snake_case_name", ["snake_case_name", "snake", "case", "name"]),
    ("ENG-1423", ["eng-1423", "eng", "1423"]),
    ("#1423", ["1423"]),
    ("v1.2.3", ["v1.2.3", "v1", "2", "3"]),
    ("sha256", ["sha256", "sha", "256"]),
    ("a3f9c2e1b7", ["a3f9c2e1b7"]),
    ("ERR_CONN_RESET", ["err_conn_reset", "err", "conn", "reset"]),
    ("0x80070005", ["0x80070005", "80070005"]),
    ("src/app/user_store.py",
     ["src/app/user_store.py", "src", "app", "user_store.py", "user", "store", "py"]),
    ("C:\\tmp\\a.txt", ["c:\\tmp\\a.txt", "c", "tmp", "a.txt", "a", "txt"]),
    ("C++ and C#", ["c++", "c", "and", "c#", "c"]),
    ("obj-c++ C++17 C#7 a#top", ["obj-c", "obj", "c", "c++", "c", "17", "c#", "c", "7", "a#top", "a", "top"]),
    ("the user's l’homme f'hello", ["the", "user", "s", "l", "homm", "f", "hello"]),
    ("⚠️Warning ✅Done", ["warn", "done"]),
    ("end. Next, (one)", ["end", "next", "on"]),
    ("café Ünïon", ["cafe", "union"]),
    ("ＡＢＣ１２", ["abc12", "abc", "12"]),
    ("Москва", ["москва"]),
    ("हिन्दी में", ["हिन्दी", "में"]),
    ("東京都 京", ["東", "京", "都", "東京", "京都", "京"]),
    ("v2東京", ["v2", "東", "京", "東京"]),
    ("", []),
    ("—!? 🙂", []),
])
def test_tokenize(text: str, want: list[str]) -> None:
    assert tokenize(text) == want


@pytest.mark.parametrize("text", [
    "\ud800 lone surrogate", "\x00\x01", "a" * 100_000, "aB" * 5_000, "x_" * 5_000, "a/" * 5_000,
    "مرحبا بالعالم", "ภาษาไทย", "한국어 문서", "e\u0301" * 50, "\u0301", "İstanbul ß ﬁ",
])
def test_odd_text_does_not_crash_or_explode(text: str) -> None:
    assert len(tokenize(text)) <= 2 * len(text)
    assert tokenize(text) == tokenize(text)


def test_piles_of_combining_marks_do_not_take_quadratic_time() -> None:
    began = time.process_time()
    tokenize("a" + "\u0301\u0316" * 100_000)
    assert time.process_time() - began < 2


# --- helpers ------------------------------------------------------------------------------------

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class Corpus:
    """A tiny stand-in for the store: the two guaranteed tables plus the index."""

    def __init__(self, index: ScopedBM25 | None = None) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            CREATE TABLE items(id TEXT PRIMARY KEY, source, container_id, kind, updated_at REAL);
            CREATE TABLE chunks(id INTEGER PRIMARY KEY, item_id, container_id, ord, start, prefix, text);
        """)
        self.index = index or ScopedBM25()
        self.index.create(self.db)
        self.live: dict[int, Chunk] = {}

    def chunk(self, id: int, container: str, text: str, prefix: str = "", kind: str = "message",
              at: datetime = T0) -> Chunk:
        chunk = Chunk(id, f"item{id}", container, 0, 0, prefix, text)
        self.db.execute("INSERT OR REPLACE INTO items VALUES(?,?,?,?,?)",
                        (chunk.item_id, container.split(":")[0], container, kind, at.timestamp()))
        self.db.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,?,?,?)",
                        (id, chunk.item_id, container, 0, 0, prefix, text))
        return chunk

    def add(self, *chunks: Chunk) -> None:
        self.index.add(self.db, chunks)
        self.live.update((c.id, c) for c in chunks)

    def remove(self, *ids: int) -> None:
        self.index.remove(self.db, [self.live[i] for i in ids])
        for i in ids:
            chunk = self.live.pop(i)
            self.db.execute("DELETE FROM chunks WHERE id=?", (i,))
            self.db.execute("DELETE FROM items WHERE id=?", (chunk.item_id,))

    def search(self, query: str, containers: Iterable[str] = ("s:a",), limit: int = 10,
               filters: Filters = Filters()) -> list[tuple[int, float]]:
        hits = self.index.search(self.db, scope(*containers), query, limit, filters)
        assert all(h.item_id == f"item{h.chunk_id}" for h in hits)
        return [(h.chunk_id, h.score) for h in hits]

    def ids(self, *args, **kwargs) -> list[int]:
        return [i for i, _ in self.search(*args, **kwargs)]


def scope(*containers: str) -> Scope:
    return Scope(Caller("p"), frozenset(containers), 1)


def reference(chunks: Iterable[Chunk], readable: set[str], query: str, limit: int,
              k1: float = 0.9, b: float = 0.4) -> list[tuple[int, float]]:
    """Textbook BM25 with Lucene's idf, over the readable chunks only."""
    docs = {c.id: Counter(tokenize(c.prefix) + tokenize(c.text))
            for c in chunks if c.container_id in readable}
    if not docs:
        return []
    average = sum(d.total() for d in docs.values()) / len(docs)
    scores: Counter[int] = Counter()
    for term, weight in Counter(tokenize(query)).items():
        if term in ("a", "by"):     # the only stopwords in WORDS
            continue
        df = sum(term in d for d in docs.values())
        idf = math.log(1 + (len(docs) - df + 0.5) / (df + 0.5))
        for id, d in docs.items():
            if term in d:
                scores[id] += weight * idf * d[term] / (d[term] + k1 * (1 - b + b * d.total() / average))
    return sorted(scores.items(), key=lambda s: (-s[1], s[0]))[:limit]


def assert_same_ranking(got: list[tuple[int, float]], want: list[tuple[int, float]]) -> None:
    """Scores must agree closely; ids may swap only where the reference scores tie to rounding."""
    assert [s for _, s in got] == pytest.approx([s for _, s in want], rel=1e-12)
    want_scores = dict(want)
    for id, score in got:
        if id in want_scores:
            assert score == pytest.approx(want_scores[id], rel=1e-12)
        else:
            assert score == pytest.approx(want[-1][1], rel=1e-12)


# --- ranking ------------------------------------------------------------------------------------


def test_finds_chunks_by_text_and_prefix() -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "retry the payment", prefix="Billing runbook"), c.chunk(2, "s:a", "lunch menu"))
    assert c.ids("payments") == [1]
    assert c.ids("billing") == [1]
    assert c.ids("absent") == []


def test_ties_are_broken_by_chunk_id_even_across_segments() -> None:
    c = Corpus()
    for i in (5, 3, 9, 1):
        c.add(c.chunk(i, "s:a" if i % 3 else "s:b", "same words"))
    assert c.ids("words", ("s:a", "s:b")) == [1, 3, 5, 9]
    assert c.ids("words", ("s:a", "s:b"), limit=2) == [1, 3]


@pytest.mark.parametrize("query", ["", "   ", "!?", '""', '"', '"--"'])
def test_queries_without_terms_return_nothing(query: str) -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "words"))
    assert c.ids(query) == []


def test_empty_scope_unknown_container_and_zero_limit_return_nothing() -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "words"))
    assert c.ids("words", ()) == []
    assert c.ids("words", ("s:nope",)) == []
    assert c.ids("words", limit=0) == []


def test_stopwords_count_only_when_the_query_has_nothing_else() -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "the the the"), c.chunk(2, "s:a", "the deploy"))
    assert c.ids("the deploy") == [2]
    assert c.ids("the") == [1, 2]


WORDS = [f"w{chr(97 + i)}x" for i in range(26)] + ["getUserById", "ENG-1423", "user_id", "a/b.py"]


def random_text(rng: random.Random) -> str:
    return " ".join(WORDS[min(int(rng.paretovariate(0.6)) - 1, len(WORDS) - 1)]
                    for _ in range(rng.randint(0, 30)))


@pytest.mark.parametrize("seed", range(25))
def test_matches_reference_bm25_through_adds_removes_and_compaction(seed: int) -> None:
    rng = random.Random(seed)
    k1, b = rng.choice([(0.9, 0.4), (1.2, 0.75), (2.0, 0.0)])
    c = Corpus(ScopedBM25(k1=k1, b=b))
    containers = [f"s:{i}" for i in range(6)]
    next_id = 1
    for _ in range(rng.randint(3, 25)):
        batch = []
        for _ in range(rng.randint(1, 12)):
            batch.append(c.chunk(next_id, rng.choice(containers), random_text(rng), prefix=rng.choice(WORDS)))
            next_id += rng.randint(1, 3)
        c.add(*batch)
        if rng.random() < 0.6:
            c.remove(*rng.sample(sorted(c.live), rng.randint(1, len(c.live))))

    def check() -> None:
        for _ in range(6):
            readable = set(rng.sample(containers, rng.randint(1, 6)))
            query = " ".join(rng.choices(WORDS, k=rng.randint(1, 5)))
            limit = rng.choice([1, 3, 10, 1000])
            got = c.search(query, readable, limit)
            assert_same_ranking(got, reference(c.live.values(), readable, query, limit, k1, b))

    check()
    for container in c.index.untidy(c.db):
        c.index.tidy(c.db, container)
    check()
    c.index.compact(c.db)
    check()


# --- access -------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(8))
def test_noninterference_with_forbidden_containers(seed: int) -> None:
    """Two databases differ only in forbidden content. The caller must not be able to tell them apart."""
    rng = random.Random(seed)
    plain, mixed = Corpus(), Corpus()
    readable, forbidden = ["s:r1", "s:r2", "g:r3"], ["s:f1", "g:f2"]
    next_id = 1
    for _ in range(20):
        shared, extra = [], []
        for _ in range(rng.randint(1, 8)):
            hidden = rng.random() < 0.5
            args = (next_id, rng.choice(forbidden if hidden else readable), random_text(rng))
            kwargs = {"kind": rng.choice(["message", "issue"]), "at": T0 + timedelta(days=rng.randint(0, 9))}
            next_id += 1
            extra.append(mixed.chunk(*args, **kwargs))
            if not hidden:
                shared.append(plain.chunk(*args, **kwargs))
        plain.add(*shared)
        mixed.add(*extra)
        if rng.random() < 0.5:
            gone = rng.sample(sorted(mixed.live), rng.randint(1, max(1, len(mixed.live) // 3)))
            plain.remove(*[i for i in gone if i in plain.live])
            mixed.remove(*gone)

    queries = [*rng.sample(WORDS, 6), "wax",
               "wax wbx getUserById", "wax wax wzx", '"wax wax"', '"user_id" wax', "nothing"]
    filters = [Filters(), Filters(sources=frozenset({"g"})), Filters(kinds=frozenset({"issue"})),
               Filters(after=T0 + timedelta(days=3), before=T0 + timedelta(days=7))]

    def results(c: Corpus) -> list[list[tuple[int, float]]]:
        # Naming a container that does not exist must look the same as well.
        return [c.search(q, names, limit, f) for q in queries for f in filters for limit in (2, 1000)
                for names in (readable, readable[:1], [*readable, "s:ghost"])]

    before = results(plain)
    assert any(before)
    assert results(mixed) == before
    for container in mixed.index.untidy(mixed.db):
        mixed.index.tidy(mixed.db, container)
        assert results(mixed) == before
    mixed.index.compact(mixed.db)
    assert results(mixed) == before
    plain.index.compact(plain.db)
    assert results(plain) == before


def test_search_reads_no_forbidden_index_rows() -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "secret plan"), c.chunk(2, "s:b", "secret plan"))
    c.db.execute("DELETE FROM chunks WHERE id=2")  # touching the forbidden chunk would now fail
    c.db.execute("UPDATE lexical_postings SET data=x'00' WHERE segment IN "
                 "(SELECT segment FROM lexical_segments WHERE container='s:b')")
    assert c.ids("secret plan") == [1]


# --- filters ------------------------------------------------------------------------------------


def test_filters_apply_before_the_limit_and_leave_scores_alone() -> None:
    c = Corpus()
    c.add(*[c.chunk(i, "s:a", "deploy deploy deploy") for i in range(1, 30)])
    c.add(c.chunk(40, "g:a", "deploy with several other words", kind="issue", at=T0 + timedelta(days=5)))
    both = ("s:a", "g:a")
    unfiltered = dict(c.search("deploy", both, limit=100))
    for f in (Filters(sources=frozenset({"g"})), Filters(kinds=frozenset({"issue", "x"})),
              Filters(after=T0 + timedelta(days=1))):
        assert c.search("deploy", both, limit=1, filters=f) == [(40, unfiltered[40])]
    assert c.ids("deploy", both, filters=Filters(sources=frozenset())) == []
    assert c.ids("deploy", both, filters=Filters(kinds=frozenset())) == []


def test_date_bounds_include_after_and_exclude_before() -> None:
    c = Corpus()
    days = [T0 + timedelta(days=d, microseconds=1) for d in range(4)]
    c.add(*[c.chunk(i, "s:a", "deploy", at=at) for i, at in enumerate(days)])
    assert c.ids("deploy", filters=Filters(after=days[1], before=days[3])) == [1, 2]


# --- phrases ------------------------------------------------------------------------------------


@pytest.mark.parametrize(("query", "want"), [
    ('"connection reset by peer"', [1]),
    ('"Connection   RESET"', [1, 2]),
    ("“connection reset”", [1, 2]),
    ('"reset connection"', []),
    ('"connection res"', []),
    ('peer "user_store.py"', [3]),
    ('"app/user_store.py"', [3]),
    ('"to be"', [4]),
    ('"connection reset" "by peer"', [1]),
    ('"title words"', [2]),
    ('"words connection"', []),
    ('"10%"', [5]),
])
def test_quoted_phrases_must_appear_exactly(query: str, want: list[int]) -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "Connection reset\n by peer"),
          c.chunk(2, "s:a", "connection reset; peer, by the way", prefix="Title words"),
          c.chunk(3, "s:a", "see src/app/user_store.py and reset the connection"),
          c.chunk(4, "s:a", "to be or not"),
          c.chunk(5, "s:a", "10% of 100"),
          c.chunk(6, "s:a", "10 of 100 title of words"))
    assert sorted(c.ids(query)) == want


@pytest.mark.parametrize(("query", "text"), [
    ('kafka "how to"', "how to deploy"),
    (" ".join(f"n{i}" for i in range(64)) + ' "zebra"', "a zebra"),
    ('"hello world"', "print(f'hello world')"),
    ('"reilly"', "o'reilly"),
    ('"Chris\'s"', "Chris's-car"),
    ('"connection reset"', "_connection reset_"),
    ('"disk full"', "⚠️disk full"),
    ('"Python"', "使用Python開発"),
    ('"京"', "東京都"),
    ("京", "東京都"),
    ('"は、美"', "東京は、美しい"),
    ('"の API"', "私の API"),
    ('"C++"', "uses C++17"),
    ('"C++"', "obj-c++ code"),
    ('"C#"', "in C#7"),
    ('"__init__"', "def __init__(self)"),
])
def test_phrases_and_words_are_found_in_awkward_text(query: str, text: str) -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", text))
    assert c.ids(query) == [1]


def test_phrase_search_looks_past_many_near_misses() -> None:
    c = Corpus()
    c.add(*[c.chunk(i, "s:a", "red blue") for i in range(1, 1500)])
    c.add(c.chunk(2000, "s:a", "blue red " + "filler " * 50))
    assert c.ids('"blue red"', limit=1) == [2000]


def test_phrase_checks_are_bounded_and_say_when_they_stopped_early(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lexical, "MAX_PHRASE_CHECKS", 100)
    c = Corpus()
    c.add(*[c.chunk(i, "s:a", "red blue") for i in range(1, 100)], c.chunk(200, "s:b", "red blue"))

    def search(query: str, limit: int, *containers: str) -> tuple[int, bool]:
        hits = c.index.search(c.db, scope(*containers), query, limit)
        return len(hits), hits.complete

    assert search('"red blue"', 1000, "s:a") == (99, True)
    c.add(c.chunk(300, "s:a", "blue red"), c.chunk(301, "s:a", "blue red"))
    assert search('"red blue"', 1000, "s:a") == (99, False)
    assert search('"red blue"', 1000, "s:b") == (1, True)       # what others can read has no effect
    assert search('"red blue"', 5, "s:a") == (5, True)          # the limit was reached first
    assert search("red blue", 1000, "s:a") == (101, True)
    assert search('"absent words"', 5, "s:a") == (0, True)


# --- updates ------------------------------------------------------------------------------------


def test_removed_chunks_disappear_and_removal_can_repeat() -> None:
    c = Corpus()
    a, b = c.chunk(1, "s:a", "alpha"), c.chunk(2, "s:a", "alpha beta")
    c.add(a, b)
    c.remove(2)
    c.index.remove(c.db, [b])
    assert c.ids("alpha") == [1]
    assert c.ids("beta") == []


def test_adding_the_same_chunk_twice_keeps_one_copy() -> None:
    c = Corpus()
    chunk = c.chunk(1, "s:a", "alpha")
    c.add(chunk)
    once = c.search("alpha")
    c.add(chunk)
    assert c.search("alpha") == once


def test_removing_everything_leaves_no_index_rows() -> None:
    c = Corpus()
    for i in range(1, 60):
        c.add(c.chunk(i, f"s:{i % 3}", f"alpha word{i}"))
    c.remove(*list(c.live))
    for table in ("lexical_postings", "lexical_segments", "lexical_lengths", "lexical_segment_data",
                  "lexical_chunks"):
        assert c.db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


def test_small_updates_keep_the_number_of_segments_low() -> None:
    c = Corpus()
    for i in range(1, 600):
        c.add(c.chunk(i, "s:a", "alpha beta"))
    assert c.db.execute("SELECT count(*) FROM lexical_segments").fetchone()[0] <= 32
    assert len(c.ids("alpha", limit=1000)) == 599


def test_compacting_one_container_leaves_the_others_alone() -> None:
    c = Corpus()
    for i in range(4):
        c.add(c.chunk(2 * i, "s:a", "alpha"), c.chunk(2 * i + 1, "s:b", "alpha"))
    c.index.compact(c.db, "s:a")
    assert c.db.execute("SELECT container, count(*) FROM lexical_segments GROUP BY 1 ORDER BY 1").fetchall() \
        == [("s:a", 1), ("s:b", 4)]


def segment_sizes(c: Corpus, container: str = "s:a") -> list[int]:
    return [docs for (docs,) in c.db.execute(
        "SELECT docs FROM lexical_segments WHERE container = ? ORDER BY docs", (container,))]


def test_tidying_merges_one_container_and_leaves_the_others_alone() -> None:
    c = Corpus()
    for i in range(4):
        c.add(c.chunk(2 * i, "s:a", "alpha"), c.chunk(2 * i + 1, "s:b", "alpha"))
    c.add(c.chunk(100, "s:tidy", "alpha"))
    assert c.index.untidy(c.db) == ["s:a", "s:b"]
    c.index.tidy(c.db, "s:a")
    assert (segment_sizes(c, "s:a"), segment_sizes(c, "s:b")) == ([4], [1, 1, 1, 1])
    assert c.index.untidy(c.db) == ["s:b"]


def test_tidying_never_merges_the_segments_of_two_sources() -> None:
    c = Corpus()
    for i in range(8):
        chunk = c.chunk(i, "s:a", "alpha")
        c.db.execute("UPDATE items SET source = ? WHERE id = ?", ("sg"[i % 2], chunk.item_id))
        c.add(chunk)
    c.index.tidy(c.db, "s:a")
    assert c.db.execute("SELECT source, docs FROM lexical_segments ORDER BY 1").fetchall() \
        == [("g", 4), ("s", 4)]
    assert c.ids("alpha", filters=Filters(sources=frozenset({"g"}))) == [1, 3, 5, 7]


def test_tidying_waits_until_enough_segments_have_gathered() -> None:
    c = Corpus()
    for i in range(lexical.MIN_TIDY - 1):
        c.add(c.chunk(i, "s:a", "alpha"))
    assert c.index.untidy(c.db) == []
    c.index.tidy(c.db, "s:a")
    assert segment_sizes(c) == [1] * (lexical.MIN_TIDY - 1)


def test_tidying_does_not_rewrite_a_large_segment_for_a_few_new_chunks(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lexical, "SMALL_SEGMENT", 10)
    c = Corpus()
    c.add(*[c.chunk(i, "s:a", "alpha") for i in range(40)])
    for i in range(40, 44):
        c.add(c.chunk(i, "s:a", "alpha"))
    c.index.tidy(c.db, "s:a")
    assert segment_sizes(c) == [4, 40]
    assert c.index.untidy(c.db) == []


def test_a_trickle_of_new_chunks_is_rewritten_a_few_times_not_every_time(
        monkeypatch: pytest.MonkeyPatch) -> None:
    c, rewritten = Corpus(), []
    write = ScopedBM25._write

    def counted(self, db, container, source, **columns):
        rewritten.append(len(columns["ids"]))
        write(self, db, container, source, **columns)
    monkeypatch.setattr(ScopedBM25, "_write", counted)
    for n in range(300):
        c.add(*[c.chunk(3 * n + i, "s:a", "alpha") for i in range(3)])
        for container in c.index.untidy(c.db):
            c.index.tidy(c.db, container)
    assert sum(rewritten) < 10 * 900        # with a merge in every round it is about 150 times
    assert len(segment_sizes(c)) < 16


def test_one_tidying_step_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lexical, "MAX_TIDY", 50)
    c = Corpus()
    for start in range(0, 70, 10):
        c.add(*[c.chunk(i, "s:a", f"alpha w{i}") for i in range(start, start + 10)])
    c.index.tidy(c.db, "s:a")
    assert segment_sizes(c) == [10, 10, 50]
    assert c.ids("alpha", limit=1000) == list(range(70))


def test_one_tidying_step_bounds_stored_docs_when_segments_have_deletions(
        monkeypatch: pytest.MonkeyPatch) -> None:
    c = Corpus()
    for start in range(0, 1250, 250):
        c.add(*[c.chunk(i, "s:a", f"alpha w{i}") for i in range(start, start + 250)])
        c.remove(*range(start, start + 60))

    rewritten: list[int] = []
    rewrite = ScopedBM25._rewrite

    def counted(self, db, segments):
        placeholders = ",".join("?" for _ in segments)
        docs = db.execute(f"SELECT sum(docs) FROM lexical_segments WHERE segment IN ({placeholders})",
                          segments).fetchone()[0]
        rewritten.append(docs)
        rewrite(self, db, segments)

    monkeypatch.setattr(ScopedBM25, "_rewrite", counted)
    c.index.tidy(c.db, "s:a")
    assert max(rewritten) <= lexical.MAX_TIDY


def test_one_write_merges_a_bounded_number_of_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lexical, "MAX_MERGE", 30)
    c = Corpus()
    for start in range(0, 400, 4):
        c.add(*[c.chunk(i, "s:a", f"alpha w{i}") for i in range(start, start + 4)])
    assert max(segment_sizes(c)) <= 30 and len(segment_sizes(c)) < 30
    assert c.ids("alpha", limit=1000) == list(range(400))


def test_a_large_segment_shares_its_partition_with_no_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lexical, "MAX_TIDY", 5)
    c = Corpus()
    c.add(c.chunk(0, "s:a", "alpha"))
    c.add(*[c.chunk(i, "s:b", "alpha") for i in range(1, 9)])
    c.add(c.chunk(20, "s:a", "alpha"))
    c.add(c.chunk(21, "s:c", "alpha"))
    partitions = {docs: segment >> lexical.PARTITION_BITS for docs, segment in c.db.execute(
        "SELECT docs, segment FROM lexical_segments ORDER BY segment")}
    small = [segment >> lexical.PARTITION_BITS for docs, segment in c.db.execute(
        "SELECT docs, segment FROM lexical_segments ORDER BY segment") if docs == 1]
    assert partitions[8] not in small and small[1] == small[2]
    assert c.ids("alpha", ("s:a", "s:b", "s:c"), limit=50) == [*range(9), 20, 21]


def test_large_containers_split_into_bounded_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lexical, "MAX_SEGMENT", 50)
    c = Corpus()
    for start in range(0, 400, 80):
        c.add(*[c.chunk(i, "s:a", f"alpha w{i}") for i in range(start, start + 80)])
    for start in range(400, 480, 20):
        c.add(*[c.chunk(i, "s:a", f"alpha w{i}") for i in range(start, start + 20)])
    c.index.compact(c.db)
    count, largest = c.db.execute("SELECT count(*), max(docs) FROM lexical_segments").fetchone()
    assert (count, largest) == (10, 50)
    assert c.ids("alpha", limit=1000) == list(range(480))


def test_updates_roll_back_with_the_transaction() -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "alpha"))
    c.db.commit()
    c.add(c.chunk(2, "s:a", "alpha"))
    c.index.remove(c.db, [c.live[1]])
    c.db.rollback()
    assert c.ids("alpha") == [1]


def test_create_can_run_twice_and_keeps_the_transaction_open() -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "alpha"))
    assert c.db.in_transaction
    c.index.create(c.db)
    assert c.db.in_transaction
    assert c.ids("alpha") == [1]


def test_search_works_on_a_read_only_connection(tmp_path) -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "alpha beta"))
    c.db.commit()
    path = tmp_path / "x.db"
    with sqlite3.connect(path) as disk:
        c.db.backup(disk)
    disk.close()
    reader = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    assert [h.chunk_id for h in c.index.search(reader, scope("s:a"), '"alpha beta"', 5)] == [1]
    reader.close()


def test_very_long_queries_are_cut_to_a_fixed_number_of_terms() -> None:
    c = Corpus()
    c.add(c.chunk(1, "s:a", "zebra"), c.chunk(2, "s:a", "apple"))
    assert c.ids("apple " + " ".join(f"n{i}" for i in range(500)) + " zebra") == [2]


def test_works_inside_the_real_store(tmp_path) -> None:
    acl = Acl("members", frozenset(), T0)
    private = Acl("restricted", frozenset({"s:u2"}), T0)
    store = SqliteStore(tmp_path / "s.db", [ScopedBM25()], clock=lambda: T0)

    def item(id: str, container: str, body: str) -> Item:
        return Item(id, "slack", container, "message", "", body, T0, T0)

    store.apply(SyncBatch(
        "slack", T0,
        containers=[Container("s:open", "slack", "channel", "open", acl),
                    Container("s:closed", "slack", "channel", "closed", private)],
        principals=[Principal("s:u1", "slack", "user", "One", "one@example.com", True),
                    Principal("s:u2", "slack", "user", "Two", "two@example.com", True)],
        items=[item("m1", "s:open", "deploy the billing service"), item("m2", "s:closed",
                    "deploy secretly")]))

    def found(email: str) -> set[str]:
        caller = Caller(store.person_for_email(email), Grant(private=True))
        with store.read() as db:
            hits = ScopedBM25().search(db, store.resolve_scope(caller), "deploying", 10)
        return {hit.item_id for hit in hits}

    assert found("one@example.com") == {"m1"}
    assert found("two@example.com") == {"m1", "m2"}
    store.apply(SyncBatch("slack", T0, items=[item("m1", "s:open", "rewritten")],
                          deleted_items=["m2"]))
    assert found("two@example.com") == set()


def work(corpus: Corpus, query: str, containers: Iterable[str]) -> int:
    """What a search costs, in SQLite's own instructions."""
    steps = 0

    def count() -> None:
        nonlocal steps
        steps += 1

    corpus.db.set_progress_handler(count, 1)
    corpus.search(query, containers)
    corpus.db.set_progress_handler(None, 0)
    return steps


def test_terms_are_not_looked_up_in_each_small_container_separately() -> None:
    """Every container has its own segment, so long questions over many containers used to be slow."""
    names = [f"s:{i}" for i in range(320)]
    corpus = Corpus()
    corpus.add(*(corpus.chunk(i, name, "ordinary words") for i, name in enumerate(names)))
    short, long = (work(corpus, " ".join(f"absent{i}" for i in range(n)), names) for n in (10, 60))
    assert (long - short) / 50 < len(names)


def test_forbidden_segments_in_between_add_no_work() -> None:
    """The end of a range may be found by the key after it, but no forbidden row is ever read."""
    corpus = Corpus()
    corpus.add(*(corpus.chunk(i, f"s:{i}", "secret plan") for i in range(60)))
    hidden = [(f"s:{i}",) for i in range(0, 60, 5)]
    readable = [f"s:{i}" for i in range(60) if i % 5]
    before = work(corpus, "secret plan", readable)
    corpus.db.executemany("DELETE FROM lexical_postings WHERE segment = "
                          "(SELECT segment FROM lexical_segments WHERE container = ?)", hidden)
    ranges = 2 * (len(hidden) + 2)      # one per term and gap, and where a partition ends
    assert abs(work(corpus, "secret plan", readable) - before) <= ranges
