import hashlib
import sqlite3
from datetime import UTC, datetime

import numpy as np
import pytest

from indexer.dense import EmbedderMismatch, ExactDense
from indexer.models import Caller, Chunk, Filters, Scope

DIM = 32


class HashEmbedder:
    """Bag of hashed words: texts sharing words are close, and nothing outside the text matters."""

    def __init__(self, name="hash", dim=DIM, fail_on=None):
        self.name, self.dim, self.fail_on = name, dim, fail_on
        self.seen: list[str] = []

    def _vector(self, text):
        vector = np.zeros(self.dim)
        for word in text.lower().split():
            digest = hashlib.sha256(word.encode()).digest()
            vector += np.random.default_rng(int.from_bytes(digest[:8], "big")).standard_normal(self.dim)
        return vector.tolist()

    def documents(self, texts):
        self.seen += texts
        if self.fail_on and any(self.fail_on in text for text in texts):
            raise RuntimeError("model crashed")
        return [self._vector(text) for text in texts]

    def query(self, text):
        self.seen.append(text)
        return self._vector(text)


def scope(*containers):
    return Scope(Caller("p1"), frozenset(containers), 1)


def make_db(path=":memory:"):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE items(id TEXT PRIMARY KEY, source, container_id, kind, updated_at REAL)")
    db.execute("CREATE TABLE chunks(id INTEGER PRIMARY KEY, item_id, container_id, ord, start, prefix, text)")
    return db


def put(db, dense, rows, source="slack", kind="message", updated_at=0.0):
    """rows: (chunk id, container, text). Each chunk gets an item of its own."""
    chunks = []
    for chunk_id, container, text in rows:
        chunk = Chunk(chunk_id, f"i{chunk_id}", container, 0, 0, "", text)
        db.execute("INSERT INTO items VALUES (?,?,?,?,?)",
                   (chunk.item_id, source, container, kind, updated_at))
        db.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?,?)",
                   (chunk.id, chunk.item_id, container, 0, 0, "", text))
        chunks.append(chunk)
    dense.add(db, chunks)
    db.commit()
    return chunks


@pytest.fixture
def db():
    connection = make_db()
    yield connection
    connection.close()


@pytest.fixture
def dense(db):
    index = ExactDense(HashEmbedder())
    index.create(db)
    return index


def ids(hits):
    return [hit.chunk_id for hit in hits]


def test_finds_the_closest_chunk_after_embedding(db, dense):
    put(db, dense, [(1, "a", "billing retries fail"), (2, "a", "lunch menu today")])
    assert dense.search(db, scope("a"), "billing retries", 5) == []
    report = dense.embed(db)
    assert (report.embedded, report.remaining, report.error) == (2, 0, None)
    hits = dense.search(db, scope("a"), "billing retries", 5)
    assert hits.complete        # dense search never stops early
    assert ids(hits) == [1, 2]
    assert hits[0].item_id == "i1"
    assert -1 <= hits[1].score < hits[0].score <= 1


def test_prefix_is_embedded_with_the_text(db, dense):
    chunk = Chunk(1, "i1", "a", 0, 0, "Payments runbook", "restart it")
    db.execute("INSERT INTO items VALUES ('i1','slack','a','message',0)")
    db.execute("INSERT INTO chunks VALUES (1,'i1','a',0,0,?,?)", (chunk.prefix, chunk.text))
    dense.add(db, [chunk])
    db.commit()
    dense.embed(db)
    assert "Payments runbook" in dense.embedder.seen[0] and "restart it" in dense.embedder.seen[0]


def test_matches_brute_force_over_many_chunks(db):
    rng = np.random.default_rng(3)
    vectors = {i: rng.standard_normal(DIM) for i in range(1, 3001)}

    class Fixed(HashEmbedder):
        def documents(self, texts):
            return [vectors[int(text)].tolist() for text in texts]

        def query(self, text):
            return query.tolist()

    query = rng.standard_normal(DIM)
    dense = ExactDense(Fixed())
    dense.create(db)
    put(db, dense, [(i, f"c{i % 7}", str(i)) for i in vectors])
    dense.embed(db)
    readable = {"c1", "c4", "c5"}
    truth = {i: v @ query / np.linalg.norm(v) / np.linalg.norm(query)
             for i, v in vectors.items() if f"c{i % 7}" in readable}
    expected = sorted(truth, key=truth.get, reverse=True)[:50]
    hits = dense.search(db, scope(*readable), "q", 50)
    # Float16 can swap two scores that differ by less than its rounding.
    assert set(ids(hits)[:45]) <= set(expected)
    assert [h.score for h in hits] == pytest.approx([truth[i] for i in expected], abs=1e-3)


def test_unreadable_unknown_and_empty_scopes_return_nothing(db, dense):
    put(db, dense, [(1, "secret", "merger plan")])
    dense.embed(db)
    dense.embedder.seen.clear()
    assert dense.search(db, scope("other"), "merger plan", 5) == []
    assert dense.search(db, scope(), "merger plan", 5) == []
    assert dense.search(db, scope("secret"), "merger plan", 0) == []


def test_noninterference_hidden_content_changes_nothing(tmp_path):
    visible = [(10 * i, f"open{i % 3}", f"deploy note {i} service{i % 5}") for i in range(1, 60)]
    # The same texts as visible chunks: hidden ties must not displace or reorder visible ones.
    hidden = [(10 * i + 1, "aa-hidden" if i % 2 else "zz-hidden", f"deploy note {i} service{i % 5}")
              for i in range(0, 60)]
    results = []
    for rows in (visible, sorted(visible + hidden)):
        db = make_db()
        dense = ExactDense(HashEmbedder())
        dense.create(db)
        put(db, dense, rows)
        dense.embed(db, batch_size=7)
        reader = scope("open0", "open1", "open2")
        results.append((
            [dense.search(db, reader, query, limit)
             for query in ("deploy service3", "note") for limit in (1, 5, 99)],
            dense.incomplete(db, reader),
        ))
        db.close()
    assert results[0] == results[1]


def test_incomplete_reports_only_the_callers_scope(db, dense):
    put(db, dense, [(1, "open", "a"), (2, "secret", "b")])
    dense.embed(db, limit=1)
    assert dense.incomplete(db, scope("open")) is False
    assert dense.incomplete(db, scope("secret")) is True
    assert dense.incomplete(db, scope()) is False


def test_ties_are_ordered_by_chunk_id(db, dense):
    put(db, dense, [(i, "a", "same words") for i in (9, 3, 5, 1)])
    dense.embed(db)
    assert ids(dense.search(db, scope("a"), "same words", 2)) == [1, 3]


def test_removed_chunks_are_gone_before_and_after_embedding(db, dense):
    chunks = put(db, dense, [(1, "a", "one"), (2, "a", "two"), (3, "a", "three")])
    dense.remove(db, chunks[:1])
    db.commit()
    dense.embed(db)
    dense.remove(db, chunks[1:2])
    assert ids(dense.search(db, scope("a"), "one two", 9)) == [3]
    assert db.execute("SELECT count(*) FROM dense_chunks").fetchone() == (1,)
    assert db.execute("SELECT count, length(vectors) FROM dense_blocks").fetchall() == [(1, DIM)]
    dense.remove(db, chunks)
    assert db.execute("SELECT count(*) FROM dense_blocks").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM dense_pending").fetchone() == (0,)


def test_chunk_removed_while_the_model_runs_is_not_stored(db):
    class Removes(HashEmbedder):
        def documents(self, texts):
            if chunks:
                dense.remove(db, [chunks.pop()])
                db.commit()
            return super().documents(texts)

    dense = ExactDense(Removes())
    dense.create(db)
    chunks = []
    chunks += put(db, dense, [(1, "a", "keep"), (2, "a", "revoked")])
    report = dense.embed(db)
    assert report.embedded == 1
    assert ids(dense.search(db, scope("a"), "revoked", 9)) == [1]


def test_no_transaction_is_open_while_the_model_runs(db):
    class Checks(HashEmbedder):
        def documents(self, texts):
            assert not db.in_transaction
            return super().documents(texts)

    dense = ExactDense(Checks())
    dense.create(db)
    put(db, dense, [(i, "a", f"t{i}") for i in range(1, 6)])
    assert dense.embed(db, batch_size=2).embedded == 5


def test_embed_pending_refuses_to_run_inside_a_transaction(db, dense):
    put(db, dense, [(1, "a", "x")])
    db.execute("BEGIN")
    with pytest.raises(RuntimeError, match="transaction"):
        dense.embed(db)


def test_filters(db, dense):
    put(db, dense, [(1, "a", "x")], source="slack", kind="message", updated_at=100)
    put(db, dense, [(2, "a", "x")], source="github", kind="issue", updated_at=200)
    dense.embed(db)

    def found(**kwargs):
        return ids(dense.search(db, scope("a"), "x", 9, Filters(**kwargs)))

    assert found(sources=frozenset({"slack"})) == [1]
    assert found(kinds=frozenset({"issue", "document"})) == [2]
    assert found(kinds=frozenset()) == []
    assert found(after=datetime.fromtimestamp(200, UTC)) == [2]
    assert found(before=datetime.fromtimestamp(200, UTC)) == [1]


def test_models_are_never_mixed(db, dense):
    put(db, dense, [(1, "a", "x")])
    dense.embed(db)
    for other in (HashEmbedder(name="other"), HashEmbedder(dim=8)):
        with pytest.raises(EmbedderMismatch):
            ExactDense(other).search(db, scope("a"), "x", 5)
        with pytest.raises(EmbedderMismatch):
            ExactDense(other).embed(db)


def test_reset_queues_everything_for_the_new_model(db, dense):
    put(db, dense, [(1, "a", "x"), (2, "a", "y")])
    dense.embed(db)
    other = ExactDense(HashEmbedder(name="other", dim=8))
    other.reset(db)
    assert other.search(db, scope("a"), "x", 5) == []
    assert other.embed(db).embedded == 2
    assert ids(other.search(db, scope("a"), "x", 5))[0] == 1


def test_a_failing_text_does_not_block_the_others(db):
    dense = ExactDense(HashEmbedder(fail_on="poison"))
    dense.create(db)
    put(db, dense, [(1, "a", "poison"), (2, "a", "fine"), (3, "a", "good")])
    first = dense.embed(db)
    assert first.error == "RuntimeError"        # the class only: messages can quote text or keys
    dense.embed(db)
    assert set(ids(dense.search(db, scope("a"), "fine good", 9))) == {2, 3}
    assert dense.incomplete(db, scope("a")) is True


@pytest.mark.parametrize("bad", [[], [[1.0] * 3], [[float("nan")] * DIM], [[0.0] * DIM]])
def test_malformed_model_output_is_rejected(db, bad):
    class Bad(HashEmbedder):
        def documents(self, texts):
            return bad

    dense = ExactDense(Bad())
    dense.create(db)
    put(db, dense, [(1, "a", "x")])
    report = dense.embed(db)
    assert report.embedded == 0 and report.remaining == 1 and report.error


def test_adding_a_chunk_again_replaces_it(db, dense):
    chunks = put(db, dense, [(1, "a", "x")])
    dense.embed(db)
    dense.add(db, chunks)
    db.commit()
    assert dense.search(db, scope("a"), "x", 5) == []
    dense.embed(db)
    assert ids(dense.search(db, scope("a"), "x", 5)) == [1]


def test_a_rolled_back_sync_leaves_no_trace(db, dense):
    db.execute("BEGIN")
    dense.add(db, [Chunk(1, "i1", "a", 0, 0, "", "x")])
    db.rollback()
    assert dense.embed(db).remaining == 0


def test_create_is_idempotent(db, dense):
    dense.create(db)


def test_embed_pending_opens_its_own_connection_and_returns_what_waits(tmp_path):
    path = tmp_path / "store.db"
    db = make_db(path)
    dense = ExactDense(HashEmbedder(fail_on="poison"), path)
    dense.create(db)
    put(db, dense, [(1, "a", "one"), (2, "a", "two"), (3, "a", "poison")])
    assert dense.embed_pending(2) == 1
    assert dense.last_error is None
    assert dense.embed_pending(2) == 1
    assert dense.last_error == "RuntimeError"
    assert set(ids(dense.search(db, scope("a"), "one", 9))) == {1, 2}
    db.close()


def test_only_narrows_within_the_scope_and_filters(db, dense):
    put(db, dense, [(1, "a", "x"), (2, "a", "x y"), (3, "secret", "x")])
    put(db, dense, [(4, "a", "x")], kind="issue")
    dense.embed(db)
    vector = dense.embedder.query("x")

    def found(only, filters=Filters()):
        return ids(dense.search_vector(db, scope("a"), vector, 9, filters, only))

    assert found({2, 1, 3, 99}) == [1, 2]
    assert found({3}) == found({99}) == found(set()) == []
    assert found({1, 4}, Filters(kinds=frozenset({"issue"}))) == [4]
    everything = dense.search_vector(db, scope("a"), vector, 9)
    assert dense.search_vector(db, scope("a"), vector, 9, only={1, 2, 4}) == everything


def test_random_updates_match_brute_force(db):
    """Many small adds and removals, so blocks fill, shrink, empty and refill."""
    rng = np.random.default_rng(5)
    dense = ExactDense(HashEmbedder())
    dense.create(db)
    live, next_id = {}, 1
    for _ in range(40):
        rows = [(next_id + i, f"c{rng.integers(3)}", f"w{rng.integers(50)} w{rng.integers(50)}")
                for i in range(30)]
        next_id += 30
        live |= {chunk.id: chunk for chunk in put(db, dense, rows)}
        dense.embed(db, batch_size=17)
        gone = rng.choice(sorted(live), 15, replace=False)
        dense.remove(db, [live.pop(int(i)) for i in gone])
        db.commit()
    query = np.array(dense.embedder.query("w1 w2"))
    query /= np.linalg.norm(query)
    truth = {}
    for chunk in live.values():
        if chunk.container_id != "c0":
            vector = np.array(dense.embedder._vector(chunk.text))
            truth[chunk.id] = vector @ query / np.linalg.norm(vector)
    found = {h.chunk_id: h.score for h in dense.search(db, scope("c1", "c2"), "w1 w2", 10_000)}
    assert found == pytest.approx(truth, abs=2e-3)
    assert db.execute("SELECT max(count) FROM dense_blocks").fetchone()[0] <= 128


def test_a_scan_does_not_sort_the_vectors(db, dense):
    """Sorting copies every vector and made searches six times slower."""
    put(db, dense, [(1, "a", "x")])
    dense.embed(db)
    statements = []
    db.set_trace_callback(statements.append)
    dense.search(db, scope("a"), "x", 5)
    db.set_trace_callback(None)
    [scan] = [s for s in statements if "FROM dense_blocks" in s]
    plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + scan))
    assert "dense_blocks_container" in plan and "TEMP B-TREE" not in plan
