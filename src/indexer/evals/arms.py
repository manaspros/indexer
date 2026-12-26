"""The configurations compared. Each adds one part to the plain agent, so a difference has one cause."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

LOCAL_RERANKER = "fastembed:Xenova/ms-marco-MiniLM-L-6-v2"
LOCAL_EMBEDDER = "fastembed:snowflake/snowflake-arctic-embed-xs"


@dataclass(frozen=True)
class Arm:
    name: str
    # retrieve: search once and score the ranking; no model runs.
    # oneshot: search once and hand the sources to the model.
    # agent: the model uses the tools itself.
    mode: Literal["retrieve", "oneshot", "agent"]
    reranker: str | None = None
    embedder: str | None = None
    extra_tools: bool = False  # get_entity and get_history
    # Approved company terms: not used, served by the tools, or given as plain text.
    terms: Literal["none", "tools", "text"] = "none"

    @property
    def tools(self) -> tuple[str, ...]:
        extra = ("get_entity", "get_history") if self.extra_tools else ()
        return ("search_context", "read_source", *extra)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


_ALL = (
    Arm("bm25", "retrieve"),
    Arm("bm25+rerank", "retrieve", reranker=LOCAL_RERANKER),
    Arm("bm25+dense", "retrieve", embedder=LOCAL_EMBEDDER),
    Arm("oneshot", "oneshot"),
    Arm("agent", "agent"),
    Arm("agent+rerank", "agent", reranker=LOCAL_RERANKER),
    Arm("agent+dense", "agent", embedder=LOCAL_EMBEDDER),
    Arm("agent+entity", "agent", extra_tools=True),
    Arm("agent+ontology", "agent", extra_tools=True, terms="tools"),
    Arm("agent+terms-as-text", "agent", terms="text"),
)
ARMS = {arm.name: arm for arm in _ALL}
