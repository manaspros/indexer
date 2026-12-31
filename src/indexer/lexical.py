"""BM25 whose statistics come only from the containers the caller can read.

Layout: chunks live in immutable segments, each belonging to one container. A posting list is stored per
term and segment, so a query reads rows of readable segments only and sums document counts and lengths over
exactly those. Rows are grouped by partition, 32 consecutive segments, then sorted by term: writes stay in
one small part of the file, and a query over many containers still finds a term's rows side by side.
Removing a chunk marks it dead at once, which takes it out of results and statistics; its postings go when
the segment is next rewritten. Small segments are merged as they pile up, and the scheduler merges what is
left with tidy(), because a search over many containers takes longer the more segments they have.

Terms are stored as 64-bit hashes, so the index holds no readable text. Two terms sharing a hash would be
treated as one word, which is improbable and affects ranking only, never access.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from functools import lru_cache
from hashlib import blake2b
from itertools import chain, groupby, pairwise, repeat

import numpy as np

from .models import Chunk, Filters, Hit, Hits, Scope
from .sql import joined

MAX_SEGMENT = 65_536        # documents; a posting stores its document number in 16 bits
PARTITION_BITS = 5          # 32 segments to a partition
FANOUT = 8                  # merge once this many segments of similar size exist in a container
MAX_MERGE = 4_096           # documents merged by one write, which bounds how long it holds the lock
MAX_TIDY = 1_000            # the same for one tidying step; a larger segment gets a partition of its own
MIN_TIDY = 4                # tidying waits for this many segments, so that few chunks are rewritten often
SMALL_SEGMENT = 100         # documents; see ScopedBM25._small_segments
MAX_QUERY_TERMS = 64        # distinct terms scored; later ones in the query are ignored
MAX_PHRASE_CHECKS = 5_000   # chunks whose text one query may read to verify phrases, best-scoring first

POSTING = np.dtype([("doc", "<u2"), ("tf", "u1")])  # term counts above 255 are stored as 255
DEAD = -1                   # length of a removed document

# Indexed, so that phrases work, but scored only in a phrase or if the query has no other terms.
# The last line is what remains of contractions such as "don't".
STOPWORDS = frozenset("""
a an and are as at be but by for from how i if in into is it its of on or our that the their then there
these they this to was we were what when where which who why will with you
s t ll re ve d m
""".split())

# --- tokenising ---------------------------------------------------------------------------------

# Python's \w leaves out the combining marks that Indic and other scripts need inside words.
# Variation selectors are marks too, but they belong to emoji.
_MARKS = "".join(c for c in map(chr, range(0x300, 0xFFFF))
                 if unicodedata.category(c) in ("Mn", "Mc") and not "\ufe00" <= c <= "\ufe0f")
_MARK_PILE = re.compile(f"([{_MARKS}]{{8}})[{_MARKS}]+")
_WORD = rf"\w[\w{_MARKS}]*"
_TOKEN = re.compile(rf"[A-Za-z](?:\+\+|\#(?![A-Za-z_]))|{_WORD}(?:[-./:\\@#]{{1,3}}{_WORD})*")
_PATH_SEPARATORS = re.compile(r"[/\\:@#]+")
_NAME_SEPARATORS = re.compile(r"[-._]+")
_ALL_SEPARATORS = re.compile(r"[-._/\\:@#+]+")
_PIECES = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_ACCENTED = re.compile("([A-Za-z])[\u0300-\u036f]+")
# Scripts written without spaces: Han, kana, Thai, Lao, Myanmar, Khmer.
_UNSPACED = ("\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3005\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
             "\uf900-\ufaff\U00020000-\U0003ffff")
_RUNS = re.compile(f"[{_UNSPACED}]+|[^{_UNSPACED}]+")
_IS_UNSPACED = re.compile(f"[{_UNSPACED}]")
_PHRASE = re.compile(r'(?<!\w)["“]([^"“”]+)["”](?!\w)')


def _normalise(text: str) -> str:
    """One form per character, and no accents on Latin letters."""
    if text.isascii():
        return text
    text = _MARK_PILE.sub(r"\1", text)     # normalising a long pile of marks takes quadratic time
    text = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text))
    return unicodedata.normalize("NFC", _ACCENTED.sub(r"\1", text))


def tokenize(text: str) -> list[str]:
    """Index terms in reading order: each word, and for identifiers and paths the whole and its parts."""
    return list(chain.from_iterable(map(_analyse, _TOKEN.findall(_normalise(text)))))


def _analyse(token: str) -> tuple[str, ...]:
    if token[-1] in "+#":                       # C++, C#
        return token.casefold(), token[0].casefold()
    if token.isalnum():
        return tuple(dict.fromkeys(_word_terms(token) + _pieces(token)))
    terms: list[str] = []
    names = [n for n in _PATH_SEPARATORS.split(token) if n]
    if len(names) > 1:
        terms.append(token.casefold())
    for name in names:
        words = [w for w in _NAME_SEPARATORS.split(name) if w]
        if len(words) > 1:
            terms.append(name.casefold())
        for word in words:
            terms += _word_terms(word)
            terms += _pieces(word)
    return tuple(dict.fromkeys(terms))


def _phrase_terms(token: str) -> list[str]:
    """Terms that every chunk containing this token contains, even inside a longer path or identifier."""
    return [term for word in _ALL_SEPARATORS.split(token) if word for term in _word_terms(word)]


def _word_terms(word: str) -> list[str]:
    if word.isascii():
        return [_stemmed(word)]
    terms = []
    for run in _RUNS.findall(word):
        if _IS_UNSPACED.match(run):
            terms += [*run, *(a + b for a, b in pairwise(run))]
        else:
            terms.append(_stemmed(run))
    return terms


def _stemmed(word: str) -> str:
    word = word.casefold()
    # Stopwords keep their form, so that a real word such as WA cannot turn into the stem of "was".
    return stem(word) if word.isascii() and word.isalpha() and word not in STOPWORDS else word


def _pieces(word: str) -> list[str]:
    """getUserById -> get, user, by, id. Hashes and encoded data are left whole."""
    if not word.isascii() or word.islower() and word.isalpha():
        return []
    pieces = _PIECES.findall(word)
    if not 1 < len(pieces) <= 12 or sum(p.isdigit() for p in pieces) > 2:
        return []
    return [_stemmed(p) for p in pieces if len(p) > 1]


# --- Porter's 1980 stemming algorithm, written from the paper -------------------------------------

_STEP2 = [("ational", "ate"), ("tional", "tion"), ("enci", "ence"), ("anci", "ance"), ("izer", "ize"),
          ("abli", "able"), ("alli", "al"), ("entli", "ent"), ("eli", "e"), ("ousli", "ous"),
          ("ization", "ize"), ("ation", "ate"), ("ator", "ate"), ("alism", "al"), ("iveness", "ive"),
          ("fulness", "ful"), ("ousness", "ous"), ("aliti", "al"), ("iviti", "ive"), ("biliti", "ble")]
_STEP3 = [("icate", "ic"), ("ative", ""), ("alize", "al"), ("iciti", "ic"), ("ical", "ic"), ("ful", ""),
          ("ness", "")]
_STEP4 = [(s, "") for s in ("ement", "ance", "ence", "able", "ible", "ment", "ant", "ent", "ion", "ism",
                            "ate", "iti", "ous", "ive", "ize", "al", "er", "ic", "ou")]
_ENDINGS2, _ENDINGS3, _ENDINGS4 = (tuple(suffix for suffix, _ in rules) for rules in (_STEP2, _STEP3, _STEP4))


def _shape(word: str) -> str:
    """The word as c and v; y is a vowel after a consonant."""
    shape = ""
    for letter in word:
        shape += "v" if letter in "aeiou" or letter == "y" and shape[-1:] == "c" else "c"
    return shape


def _measure(word: str) -> int:
    return _shape(word).count("vc")


def _ends_cvc(word: str) -> bool:
    return _shape(word).endswith("cvc") and word[-1] not in "wxy"


def _replace_suffix(word: str, rules: list[tuple[str, str]], endings: tuple[str, ...],
                    min_measure: int) -> str:
    if not word.endswith(endings):      # one fast check, as most words match no rule
        return word
    for suffix, new in rules:
        if word.endswith(suffix):
            base = word[:-len(suffix)]
            if _measure(base) >= min_measure and (suffix != "ion" or base.endswith(("s", "t"))):
                return base + new
            return word
    return word


def stem(word: str) -> str:
    """Stem a lowercase ASCII word."""
    if len(word) <= 2 or len(word) > 40:
        return word
    if word.endswith(("sses", "ies")):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]

    if word.endswith("eed"):
        if _measure(word[:-3]) > 0:
            word = word[:-1]
    else:
        base = word[:-2] if word.endswith("ed") else word[:-3] if word.endswith("ing") else ""
        if "v" in _shape(base):
            word = base
            if word.endswith(("at", "bl", "iz")):
                word += "e"
            elif word[-1:] == word[-2:-1] and _shape(word)[-1] == "c" and word[-1] not in "lsz":
                word = word[:-1]
            elif _measure(word) == 1 and _ends_cvc(word):
                word += "e"
    if word.endswith("y") and "v" in _shape(word[:-1]):
        word = word[:-1] + "i"

    word = _replace_suffix(word, _STEP2, _ENDINGS2, 1)
    word = _replace_suffix(word, _STEP3, _ENDINGS3, 1)
    word = _replace_suffix(word, _STEP4, _ENDINGS4, 2)
    if word.endswith("e"):
        measure = _measure(word[:-1])
        if measure > 1 or measure == 1 and not _ends_cvc(word[:-1]):
            word = word[:-1]
    if word.endswith("ll") and _measure(word) > 1:
        word = word[:-1]
    return word


def _hash(term: str) -> int:
    digest = blake2b(term.encode("utf-8", "surrogatepass"), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


@lru_cache(maxsize=1 << 17)
def _cached_hashes(token: str) -> tuple[int, ...]:
    return tuple(map(_hash, _analyse(token)))


def _token_hashes(token: str) -> tuple[int, ...]:
    # Long tokens are mostly unique, so caching them would only cost memory.
    return _cached_hashes(token) if len(token) <= 40 else tuple(map(_hash, _analyse(token)))


def _text_hashes(text: str) -> Iterable[int]:
    return chain.from_iterable(map(_token_hashes, _TOKEN.findall(_normalise(text))))


# --- phrases --------------------------------------------------------------------------------------


def _flat(text: str) -> str:
    return " ".join(_normalise(text).casefold().split())


class _Phrase:
    """A quoted phrase, found only where it is not cut out of a longer word. A part of an identifier or
    a stretch of unspaced script counts as a word."""

    def __init__(self, phrase: str) -> None:
        letter = rf"[^\W_{_UNSPACED}]"
        self.flat = _flat(phrase)
        before = f"(?<!{letter})" if re.match(letter, self.flat[0]) else ""
        after = f"(?!{letter})" if re.match(letter, self.flat[-1]) else ""
        self.pattern = re.compile(before + re.escape(self.flat) + after)

    def within(self, flat_text: str) -> bool:
        return self.flat in flat_text and self.pattern.search(flat_text) is not None


def holds_phrase(text: str, phrase: str) -> bool:
    return any(map(str.isalnum, phrase)) and _Phrase(phrase).within(_flat(text))


# --- the index ------------------------------------------------------------------------------------

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS lexical_segments(
        segment INTEGER PRIMARY KEY, container TEXT NOT NULL, source TEXT NOT NULL,
        docs INTEGER NOT NULL, live INTEGER NOT NULL, tokens INTEGER NOT NULL)  -- tokens: of live documents
    """,
    "CREATE INDEX IF NOT EXISTS lexical_segments_container ON lexical_segments(container)",
    # Apart from the segment table, which every query scans, and from the data that never changes.
    "CREATE TABLE IF NOT EXISTS lexical_lengths(segment INTEGER PRIMARY KEY, lengths BLOB NOT NULL)",
    """CREATE TABLE IF NOT EXISTS lexical_segment_data(
        segment INTEGER PRIMARY KEY, ids BLOB NOT NULL, updated BLOB NOT NULL, kinds BLOB NOT NULL,
        terms BLOB NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS lexical_postings(
        partition INTEGER NOT NULL, term INTEGER NOT NULL, segment INTEGER NOT NULL, data BLOB NOT NULL,
        PRIMARY KEY(partition, term, segment)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS lexical_chunks(
        id INTEGER PRIMARY KEY, segment INTEGER NOT NULL, doc INTEGER NOT NULL)""",
)
_IN = "IN (SELECT value FROM json_each(?))"


class ScopedBM25:
    """A ports.ChunkIndex. Scores as Lucene does, except that document lengths are exact."""

    def __init__(self, k1: float = 0.9, b: float = 0.4) -> None:
        self.k1 = k1
        self.b = b

    def create(self, db: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            db.execute(statement)

    # Writing

    def add(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None:
        unique = {c.id: c for c in chunks}
        self._remove(db, unique)
        item_ids = json.dumps(list({c.item_id for c in unique.values()}))
        items = {id: rest for id, *rest in
                 db.execute(f"SELECT id, source, kind, updated_at FROM items WHERE id {_IN}", (item_ids,))}
        groups: dict[tuple[str, str], list[Chunk]] = defaultdict(list)
        for chunk in unique.values():
            groups[chunk.container_id, items[chunk.item_id][0]].append(chunk)
        for (container, source), group in groups.items():
            for start in range(0, len(group), MAX_SEGMENT):
                part = group[start:start + MAX_SEGMENT]
                tokens = [[*_text_hashes(c.prefix), *_text_hashes(c.text)] for c in part]
                lengths = np.fromiter(map(len, tokens), np.int32, len(part))
                term = np.fromiter(chain.from_iterable(tokens), np.int64, int(lengths.sum()))
                doc = np.repeat(np.arange(len(part)), lengths)
                order = np.argsort(term, kind="stable")
                term, doc = term[order], doc[order]
                first = _run_starts(term, doc)
                counts = np.diff(np.append(first, len(term)))
                self._write(db, container, source,
                            ids=np.array([c.id for c in part], np.int64), lengths=lengths,
                            updated=np.array([items[c.item_id][2] for c in part], np.float64),
                            kinds=np.array([_hash(items[c.item_id][1]) for c in part], np.int64),
                            term=term[first], doc=doc[first], tf=np.minimum(counts, 255))
            self._merge_similar_sizes(db, container, source)

    def remove(self, db: sqlite3.Connection, chunks: Sequence[Chunk]) -> None:
        self._remove(db, [c.id for c in chunks])

    def compact(self, db: sqlite3.Connection, container: str | None = None) -> None:
        """Purge removed chunks and merge segments as far as the size limit allows. Results do not change.

        For an administrator: one call can hold the write lock for seconds. The scheduler uses tidy().
        """
        for _, segments in self._segments(db, container):
            batch: list[tuple[int, int, int]] = []
            for segment, docs, live in segments:
                if batch and sum(b[2] for b in batch) + live > MAX_SEGMENT:
                    self._compact_batch(db, batch)
                    batch = []
                batch.append((segment, docs, live))
            self._compact_batch(db, batch)

    def untidy(self, db: sqlite3.Connection) -> list[str]:
        """Containers that tidy() would change. For the scheduler only: it covers every container."""
        return list(dict.fromkeys(container for container, _ in self._small_segments(db)))

    def tidy(self, db: sqlite3.Connection, container: str) -> None:
        """One short step of merging within one container, for each of its sources. Results do not change."""
        for _, segments in self._small_segments(db, container):
            self._rewrite(db, segments)

    def _small_segments(self, db: sqlite3.Connection,
                        container: str | None = None) -> list[tuple[str, list[int]]]:
        """Per container and source, the smallest segments that fit into one step, if they are enough.

        A segment larger than all smaller ones together is left out, unless it is small, so a chunk is
        rewritten only a few times while a container grows. The budget counts stored documents, because
        rewrite() loads dead documents too. If even the smallest is over MAX_TIDY / MIN_TIDY,
        nothing is merged here: _merge_similar_sizes does it when FANOUT of a similar size have gathered."""
        found = []
        for name, segments in self._segments(db, container):
            chosen: list[int] = []
            total = 0
            for segment, docs, _ in segments:
                if total + docs > MAX_TIDY or chosen and docs > max(SMALL_SEGMENT, total):
                    break
                chosen.append(segment)
                total += docs
            if len(chosen) >= MIN_TIDY:
                found.append((name, chosen))
        return found

    def _segments(self, db: sqlite3.Connection,
                  container: str | None) -> list[tuple[str, list[tuple[int, int, int]]]]:
        """(segment, docs, live), smallest first, for each source of one container or of every container."""
        only, wanted = ("", ()) if container is None else ("WHERE container = ? ", (container,))
        rows = db.execute(f"SELECT container, source, segment, docs, live FROM lexical_segments {only}"
                          "ORDER BY container, source, live, segment", wanted).fetchall()
        return [(name, [(segment, docs, live) for *_, segment, docs, live in group])
                for (name, _), group in groupby(rows, key=lambda r: r[:2])]

    def _compact_batch(self, db: sqlite3.Connection, batch: list[tuple[int, int, int]]) -> None:
        if len(batch) > 1 or any(docs != live for _, docs, live in batch):
            self._rewrite(db, [segment for segment, *_ in batch])

    def _remove(self, db: sqlite3.Connection, ids: Iterable[int]) -> None:
        wanted = json.dumps(list(ids))
        by_segment: dict[int, list[int]] = defaultdict(list)
        for segment, doc in db.execute(f"SELECT segment, doc FROM lexical_chunks WHERE id {_IN}", (wanted,)):
            by_segment[segment].append(doc)
        db.execute(f"DELETE FROM lexical_chunks WHERE id {_IN}", (wanted,))
        for segment, docs in by_segment.items():
            [blob] = db.execute("SELECT lengths FROM lexical_lengths WHERE segment=?", (segment,)).fetchone()
            lengths = np.frombuffer(blob, np.int32).copy()
            lengths[docs] = DEAD
            alive = lengths[lengths != DEAD]
            db.execute("UPDATE lexical_lengths SET lengths=? WHERE segment=?", (lengths.tobytes(), segment))
            db.execute("UPDATE lexical_segments SET live=?, tokens=? WHERE segment=?",
                       (len(alive), int(alive.sum()), segment))
            if len(alive) <= 0.75 * len(lengths):
                self._rewrite(db, [segment])

    def _merge_similar_sizes(self, db: sqlite3.Connection, container: str, source: str) -> None:
        """Keeps segments few, and each chunk is rewritten only about once per size tier.

        Merging stops at MAX_MERGE, so a large container keeps several segments."""
        merged = True
        while merged:
            merged = False
            tiers: dict[int, list[tuple[int, int]]] = defaultdict(list)
            for docs, segment in db.execute(
                    "SELECT docs, segment FROM lexical_segments WHERE container=? AND source=? "
                    "ORDER BY docs, segment", (container, source)):
                tiers[int(math.log(docs, FANOUT))].append((docs, segment))
            for tier in tiers.values():
                sizes = np.cumsum([docs for docs, _ in tier])
                fitting = int((sizes <= min(MAX_MERGE, MAX_SEGMENT)).sum())
                if len(tier) >= FANOUT and fitting > 1:
                    self._rewrite(db, [segment for _, segment in tier[:fitting]])
                    merged = True
                    break

    def _rewrite(self, db: sqlite3.Connection, segments: list[int]) -> None:
        """Replace segments of one container by a single one holding their live documents."""
        columns: dict[str, list[np.ndarray]] = defaultdict(list)
        total = 0
        for segment in segments:
            container, source, lengths, ids, updated, kinds, terms = db.execute(
                "SELECT container, source, lengths, ids, updated, kinds, terms FROM lexical_segments "
                "JOIN lexical_lengths USING(segment) JOIN lexical_segment_data USING(segment) "
                "WHERE segment=?",
                (segment,)).fetchone()
            lengths = np.frombuffer(lengths, np.int32)
            alive = lengths != DEAD
            rows = db.execute(
                f"DELETE FROM lexical_postings WHERE partition=? AND segment=? AND term {_IN} "
                "RETURNING term, data", (segment >> PARTITION_BITS, segment,
                                         json.dumps(np.frombuffer(terms, np.int64).tolist()))).fetchall()
            for table in ("lexical_segments", "lexical_lengths", "lexical_segment_data"):
                db.execute(f"DELETE FROM {table} WHERE segment=?", (segment,))

            postings = np.frombuffer(b"".join(data for _, data in rows), POSTING)
            term = np.repeat(np.array([t for t, _ in rows], np.int64),
                             [len(data) // POSTING.itemsize for _, data in rows])
            keep = alive[postings["doc"]]
            columns["term"].append(term[keep])
            columns["doc"].append((total + np.cumsum(alive) - 1)[postings["doc"][keep]])
            columns["tf"].append(postings["tf"][keep])
            columns["lengths"].append(lengths[alive])
            columns["ids"].append(np.frombuffer(ids, np.int64)[alive])
            columns["updated"].append(np.frombuffer(updated, np.float64)[alive])
            columns["kinds"].append(np.frombuffer(kinds, np.int64)[alive])
            total += int(alive.sum())
        if not total:
            return
        merged = {name: np.concatenate(parts) for name, parts in columns.items()}
        order = np.argsort(merged["term"], kind="stable")  # documents stay in ascending order within a term
        for name in ("term", "doc", "tf"):
            merged[name] = merged[name][order]
        self._write(db, container, source, **merged)

    def _write(self, db: sqlite3.Connection, container: str, source: str, *, ids: np.ndarray,
               lengths: np.ndarray, updated: np.ndarray, kinds: np.ndarray, term: np.ndarray,
               doc: np.ndarray, tf: np.ndarray) -> None:
        """Store one segment. term, doc and tf are parallel, sorted by term and then document."""
        last, last_docs = db.execute(
            "SELECT segment, docs FROM lexical_segments ORDER BY segment DESC LIMIT 1").fetchone() or (0, 0)
        segment = last + 1
        if max(last_docs, len(ids)) > MAX_TIDY:
            # Rows of a partition are sorted by term, so a small write next to a large segment changes
            # nearly all of its pages.
            segment = ((last >> PARTITION_BITS) + 1) << PARTITION_BITS
        db.execute("INSERT INTO lexical_segments VALUES(?,?,?,?,?,?)",
                   (segment, container, source, len(ids), len(ids), int(lengths.sum())))
        db.execute("INSERT INTO lexical_lengths VALUES(?,?)", (segment, lengths.tobytes()))
        first = _run_starts(term)
        terms = term[first]
        db.execute("INSERT INTO lexical_segment_data VALUES(?,?,?,?,?)",
                   (segment, ids.tobytes(), updated.tobytes(), kinds.tobytes(), terms.tobytes()))
        db.executemany("INSERT OR REPLACE INTO lexical_chunks VALUES(?,?,?)",
                       zip(ids.tolist(), repeat(segment), range(len(ids)), strict=False))
        postings = np.empty(len(term), POSTING)
        postings["doc"], postings["tf"] = doc, tf
        data = postings.tobytes()
        cuts = [*(first * POSTING.itemsize).tolist(), len(data)]
        blobs = [data[a:b] for a, b in pairwise(cuts)]
        db.executemany("INSERT INTO lexical_postings VALUES(?,?,?,?)",
                       zip(repeat(segment >> PARTITION_BITS), terms.tolist(), repeat(segment), blobs,
                           strict=False))

    # Reading

    def search(self, db: sqlite3.Connection, scope: Scope, query: str, limit: int,
               filters: Filters = Filters()) -> Hits:
        """Every word is optional, but a "quoted phrase" with at least one word must appear in the chunk.

        Filters select results; they never change scores. db must hold one snapshot, as Store.read() does.
        """
        if limit <= 0 or not scope.containers:
            return Hits()
        phrases = []
        required: set[int] = set()
        for phrase in _PHRASE.findall(query):
            words = {_hash(t) for token in _TOKEN.findall(_normalise(phrase)) for t in _phrase_terms(token)}
            if words:
                phrases.append(_Phrase(phrase))
                required |= words
        weights = _query_weights(query, required)
        if not weights:
            return Hits()

        view = _ScopeView(db, scope)
        if not view.tokens:
            return Hits()
        postings = view.postings(weights.keys() | required)
        if not required <= postings.keys():
            return Hits()
        average = view.tokens / view.live
        scores = np.zeros(view.docs)
        for term, weight in weights.items():
            if term in postings:
                docs, tf = postings[term]
                idf = math.log(1 + (view.live - len(docs) + 0.5) / (len(docs) + 0.5))
                norm = self.k1 * (1 - self.b + self.b * view.lengths[docs] / average)
                scores[docs] += weight * idf * tf / (tf + norm)

        allowed = np.ones(view.docs, bool) if phrases else scores > 0
        for term in required:
            has_term = np.zeros(view.docs, bool)
            has_term[postings[term][0]] = True
            allowed &= has_term
        view.apply_filters(filters, allowed)
        found = np.flatnonzero(allowed)
        wanted = MAX_PHRASE_CHECKS if phrases else limit
        complete = len(found) <= wanted
        if not complete:
            cutoff = np.partition(scores[found], len(found) - wanted)[len(found) - wanted]
            found = found[scores[found] >= cutoff]
        ranked = view.ranked(found, scores[found])[:wanted]
        if not phrases:
            return Hits(_hits(db, scope, ranked, []))

        hits = Hits()
        start, size = 0, min(max(64, 2 * limit), 4096)
        while start < len(ranked) and len(hits) < limit:
            hits += _hits(db, scope, ranked[start:start + size], phrases)
            start, size = start + size, min(2 * size, 4096)
        hits.complete = complete or len(hits) >= limit
        del hits[limit:]
        return hits


class _ScopeView:
    """The readable segments, laid end to end so that every readable document has one number."""

    def __init__(self, db: sqlite3.Connection, scope: Scope) -> None:
        self.db = db
        # A column at a time: a list per segment would be built while holding the interpreter lock.
        segments, sources, sizes, live, tokens = db.execute(
            "SELECT json_group_array(segment), json_group_array(source), json_group_array(docs), "
            f"total(live), total(tokens) FROM lexical_segments WHERE container {_IN}",
            (json.dumps(list(scope.containers)),)).fetchone()
        segments = np.array(json.loads(segments), np.int64)
        order = np.argsort(segments)        # segment numbers are unique
        self.segments = segments[order]
        sources = json.loads(sources)
        self.sources = [sources[i] for i in order.tolist()]
        self.sizes = np.array(json.loads(sizes), np.int64)[order]
        self.live = int(live)
        self.tokens = int(tokens)
        self.docs = int(self.sizes.sum())
        self.starts = np.cumsum(self.sizes) - self.sizes
        self.lengths = np.full(self.docs, DEAD, np.int32)
        self.matched: list[int] = []

    def postings(self, terms: Iterable[int]) -> dict[int, tuple[np.ndarray, np.ndarray]]:
        """Live documents and term counts for each term that occurs. Also loads the lengths they need."""
        runs = json.dumps(self._runs())
        parts = {}
        for term in terms:
            segments, sizes, data = self.db.execute(
                "WITH runs AS MATERIALIZED "
                "(SELECT value ->> 0 AS first, value ->> 1 AS last FROM json_each(?)) "
                f"SELECT json_group_array(p.segment), json_group_array(length(p.data)), {joined('p.data')} "
                f"FROM runs CROSS JOIN lexical_postings AS p ON p.partition = runs.first >> {PARTITION_BITS} "
                "AND p.term = ? AND p.segment BETWEEN runs.first AND runs.last", (runs, term)).fetchone()
            if data:
                parts[term] = self._at(json.loads(segments)), np.array(json.loads(sizes)), data
        if not parts:
            return {}
        self.matched = self.segments[np.unique(np.concatenate([at for at, *_ in parts.values()]))].tolist()
        self._load("lexical_lengths", "lengths", self.matched, self.lengths)

        found = {}
        for term, (at, sizes, data) in parts.items():
            postings = np.frombuffer(data, POSTING)
            docs = np.repeat(self.starts[at], sizes // POSTING.itemsize) + postings["doc"]
            alive = self.lengths[docs] != DEAD
            if alive.any():
                found[term] = docs[alive], postings["tf"][alive].astype(np.float64)
        return found

    def _at(self, segments: list[int]) -> np.ndarray:
        """Positions of these segments among the readable ones."""
        return np.searchsorted(self.segments, segments)

    def _runs(self) -> list[tuple[int, int]]:
        """First and last of each unbroken run of readable segments in one partition.

        One lookup covers a run, and it never reads a hidden segment's row, because a gap ends the run."""
        if not len(self.segments):
            return []
        breaks = np.flatnonzero((np.diff(self.segments) != 1)
                                | (np.diff(self.segments >> PARTITION_BITS) != 0)) + 1
        first, last = np.append(0, breaks), np.append(breaks, len(self.segments)) - 1
        return list(zip(self.segments[first].tolist(), self.segments[last].tolist(), strict=True))

    def apply_filters(self, filters: Filters, allowed: np.ndarray) -> None:
        if filters.sources is not None:
            allowed &= np.repeat(np.array([s in filters.sources for s in self.sources], bool), self.sizes)
        if filters.kinds is not None:
            kinds = self._load("lexical_segment_data", "kinds", self.matched, np.zeros(self.docs, np.int64))
            allowed &= np.isin(kinds, [_hash(k) for k in filters.kinds])
        if filters.after is not None or filters.before is not None:
            updated = self._load("lexical_segment_data", "updated", self.matched, np.zeros(self.docs))
            if filters.after is not None:
                allowed &= updated >= filters.after.timestamp()
            if filters.before is not None:
                allowed &= updated < filters.before.timestamp()

    def ranked(self, docs: np.ndarray, scores: np.ndarray) -> list[tuple[int, float]]:
        """(chunk id, score), best first; equal scores in chunk id order."""
        needed = np.unique(np.searchsorted(self.starts, docs, side="right") - 1)
        ids = self._load("lexical_segment_data", "ids", self.segments[needed].tolist(),
                         np.zeros(self.docs, np.int64))[docs]
        order = np.lexsort((ids, -scores))
        return list(zip(ids[order].tolist(), scores[order].tolist(), strict=True))

    def _load(self, table: str, column: str, segments: list[int], into: np.ndarray) -> np.ndarray:
        found, data = self.db.execute(f"SELECT json_group_array(segment), {joined(column)} FROM {table} "
                                      f"WHERE segment {_IN}", (json.dumps(segments),)).fetchone()
        if data:
            at = self._at(json.loads(found))
            values, done = np.frombuffer(data, into.dtype), 0
            for start, size in zip(self.starts[at].tolist(), self.sizes[at].tolist(), strict=True):
                into[start:start + size] = values[done:done + size]
                done += size
        return into


def _run_starts(*columns: np.ndarray) -> np.ndarray:
    """Positions where any of the sorted, parallel columns changes value."""
    if not len(columns[0]):
        return np.zeros(0, np.int64)
    changed = np.ones(len(columns[0]), bool)
    changed[1:] = np.logical_or.reduce([c[1:] != c[:-1] for c in columns])
    return np.flatnonzero(changed)


def _query_weights(query: str, in_phrases: set[int]) -> dict[int, int]:
    counts = Counter(tokenize(query))
    content = [t for t in counts if t not in STOPWORDS or _hash(t) in in_phrases] or list(counts)
    return {_hash(t): counts[t] for t in content[:MAX_QUERY_TERMS]}


def _hits(db: sqlite3.Connection, scope: Scope, ranked: list[tuple[int, float]],
          phrases: list[_Phrase]) -> list[Hit]:
    """Look up the chunks, keeping order. Rechecks the container, and any phrases against the text."""
    text = "prefix, text" if phrases else "'', ''"
    rows = {id: rest for id, *rest in db.execute(
        f"SELECT id, item_id, container_id, {text} FROM chunks WHERE id {_IN}",
        (json.dumps([id for id, _ in ranked]),))}
    hits = []
    for id, score in ranked:
        item_id, container, prefix, body = rows.get(id, (None, None, "", ""))
        if container not in scope.containers:
            continue
        flat = (_flat(prefix), _flat(body)) if phrases else ()
        if all(any(p.within(part) for part in flat) for p in phrases):
            hits.append(Hit(id, item_id, score))
    return hits
