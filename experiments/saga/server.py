"""MCP server for the agent arm: search and open over the corpus. Logs every call to $CALL_LOG."""
import builtins, json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mcp.server.mcpserver import MCPServer
from store import Store, passage, short_id

store = Store()
app = MCPServer("company")
PAGE = 12000


def log(**kw):
    with builtins.open(os.environ["CALL_LOG"], "a", encoding="utf8") as f:
        f.write(json.dumps({"t": time.time(), **kw}) + "\n")


@app.tool()
def search(query: str, limit: int = 10) -> str:
    """Keyword (BM25) search over all company documents, messages, tickets and emails.
    Returns up to 10 results with id, source and best-matching passage. Use specific names, ids and terms."""
    paths = store.search(query, max(1, min(limit, 10)))
    docs = store.texts(paths)
    log(tool="search", query=query, paths=paths)
    out = []
    for p in paths:
        src, text = docs[p]
        at, snip = passage(text, query)
        out.append(f"[{short_id(p)}] source={src} chars={len(text)} passage_at={at}\n{text[:160]}\n...\n{snip}")
    return "\n\n".join(out) or "No results. Try fewer or different terms."


@app.tool()
def open(id: str, offset: int = 0) -> str:
    """Read a document by id, 12,000 characters at a time, starting at offset."""
    p = store.path_of(id.strip("[] "))
    log(tool="open", id=id, path=p, offset=offset)
    if not p:
        return f"Unknown id {id!r}. Use an id returned by search."
    src, text = store.texts([p])[p]
    end = offset + PAGE
    more = f"\n[{len(text) - end} more characters; call open with offset={end}]" if end < len(text) else ""
    return f"[{id}] source={src} chars {offset}-{min(end, len(text))} of {len(text)}\n{text[offset:end]}{more}"


app.run()
