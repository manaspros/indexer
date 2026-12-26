"""Read-only access to the normalised EnterpriseSaga corpus: BM25 search and document text."""
import hashlib, os, re
import duckdb, tantivy

DATA = os.environ["SAGA_DATA"]
CORPUS = f"{DATA}/corpus_norm.parquet"


def clean(q):
    return re.sub(r"[\W_]+", " ", q).lower().strip()


def short_id(path):
    return "d" + hashlib.sha1(path.encode()).hexdigest()[:14]


class Store:
    def __init__(self):
        sb = tantivy.SchemaBuilder()
        sb.add_text_field("id", stored=True, tokenizer_name="raw")
        sb.add_text_field("t", stored=False, tokenizer_name="en_stem", index_option="freq")
        self.index = tantivy.Index(sb.build(), path=f"{DATA}/tantivy")
        self.index.reload()
        self.db = duckdb.connect(os.environ["SAGA_DB"], read_only=True)

    def search(self, query, k):
        q = clean(query)
        if not q:
            return []
        s = self.index.searcher()
        return [s.doc(a)["id"][0] for _, a in s.search(self.index.parse_query(q, ["t"]), k).hits]

    def texts(self, paths):
        rows = self.db.cursor().execute(
            "select path, source, text from docs where path in (select unnest(?))", [list(paths)]).fetchall()
        return {p: (s, t) for p, s, t in rows}

    def path_of(self, sid):
        r = self.db.cursor().execute("select path from docs where sid = ?", [sid]).fetchone()
        return r and r[0]


def passage(text, query, size=700):
    """The window holding the most distinct query terms."""
    terms = {w for w in clean(query).split() if len(w) > 2}
    best, best_n = 0, -1
    for i in range(0, max(1, len(text)), size // 2):
        n = len(terms & set(clean(text[i:i + size]).split()))
        if n > best_n:
            best, best_n = i, n
    return best, text[best:best + size]
