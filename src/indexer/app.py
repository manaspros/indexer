"""Puts the parts together, the same way for the command line, the tests and the benchmark."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from .auth import AgentTokens
from .config import Config
from .connectors.slack import show_channels
from .dense import EmbedReport, ExactDense
from .knowledge import extract_refs
from .lexical import ScopedBM25
from .ontology import Glossary, load_terms
from .ports import ChunkIndex, Embedder, Reranker, Searcher
from .rank import SearchConfig, SearchPipeline
from .store import SqliteStore

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer
    from starlette.applications import Starlette

    from .server import SessionSource


@dataclass
class App:
    config: Config
    store: SqliteStore
    searcher: Searcher
    glossary: Glossary | None
    embed: Callable[[int], EmbedReport] | None      # None when semantic search is off
    tidy: Callable[[], Iterator[None]] | None = None    # each step is one short transaction

    def embed_pending(self, limit: int) -> int:
        """Embed up to `limit` chunks and return how many still wait. 0 when semantic search is off."""
        return self.embed(limit).remaining if self.embed else 0

    def server(self, session: SessionSource) -> MCPServer:
        """An MCP server for whoever `session` says is calling. See server.token_session."""
        from .server import build_server  # loading MCP takes seconds, and most commands do not serve
        return build_server(self.config, self.store, self.searcher, session,
                            show_text={"slack": show_channels}, glossary=self.glossary)

    def http(self, tokens: AgentTokens) -> Starlette:
        from .server import http_app
        return http_app(self.config, self.store, self.searcher, tokens,
                        show_text={"slack": show_channels}, glossary=self.glossary)

    def close(self) -> None:
        self.store.close()


def build(config: Config, embedder: Embedder | None = None, reranker: Reranker | None = None,
          glossary: Glossary | None = None, max_age_restricted: timedelta | None = None,
          max_age_members: timedelta | None = None) -> App:
    """Anything left out comes from the settings. The caller closes the result."""
    if embedder is None and config.semantic_search:
        from .models_local import FastEmbedEmbedder
        embedder = FastEmbedEmbedder()
    if reranker is None and config.rerank:
        from .models_local import EttinReranker
        reranker = EttinReranker(config.reranker_folder)
    terms = config.home / "terms.json"
    if glossary is None and terms.exists():
        glossary = load_terms(terms)

    lexical = ScopedBM25()
    # Always registered, so that deletions reach vectors, and new text is queued, even while it is off.
    dense = ExactDense(embedder, config.db_path)
    indexes: list[ChunkIndex] = [lexical, dense]
    store = SqliteStore(config.db_path, indexes, config.admin_rules, extract_refs,
                        max_age_restricted=max_age_restricted or config.max_age_restricted,
                        max_age_members=max_age_members or config.max_age_members)
    return App(config, store, SearchPipeline(store, lexical, dense if embedder else None,
                                             reranker=reranker,
                                             config=SearchConfig(rerank_depth=config.rerank_depth)),
               glossary, partial(_embed, dense, config.db_path) if embedder else None,
               partial(_tidy, store, lexical))


def _tidy(store: SqliteStore, lexical: ScopedBM25) -> Iterator[None]:
    """Merge small parts of the keyword index: one step for each container that needs it now.

    What a sync adds meanwhile waits for the next run, or a run beside a long import would not end."""
    with closing(store.read()) as db:
        untidy = lexical.untidy(db)
    for container in untidy:
        store.maintain(partial(lexical.tidy, container=container))
        yield


def _embed(dense: ExactDense, path: Path, limit: int) -> EmbedReport:
    with closing(sqlite3.connect(path, isolation_level=None, timeout=30)) as db:
        return dense.embed(db, limit)
