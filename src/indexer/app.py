"""Puts the parts together, the same way for the command line, the tests and the benchmark."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING

from .auth import AgentTokens
from .config import Config
from .connectors.slack import show_channels
from .dense import ExactDense
from .knowledge import extract_refs
from .lexical import ScopedBM25
from .ontology import Glossary, load_terms
from .ports import ChunkIndex, Embedder, Reranker, Searcher
from .rank import SearchPipeline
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
    embed_pending: Callable[[int], int] | None      # None when semantic search is off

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
    terms = config.home / "terms.json"
    if glossary is None and terms.exists():
        glossary = load_terms(terms)

    lexical = ScopedBM25()
    dense = ExactDense(embedder, config.db_path) if embedder else None
    indexes: list[ChunkIndex] = [lexical, dense] if dense else [lexical]
    store = SqliteStore(config.db_path, indexes, config.admin_rules, extract_refs,
                        max_age_restricted=max_age_restricted or config.max_age_restricted,
                        max_age_members=max_age_members or config.max_age_members)
    return App(config, store, SearchPipeline(store, lexical, dense, reranker=reranker), glossary,
               partial(_embed, dense) if dense else None)


def _embed(dense: ExactDense, limit: int) -> int:
    """Embed up to `limit` chunks and return how many still wait."""
    report = dense.embed_pending(limit)
    if report.error:
        raise RuntimeError("embedding failed")
    return report.remaining
