"""The configurations compared. Each adds one part to the plain agent, so a difference has one cause."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

LOCAL_RERANKER = "fastembed:Xenova/ms-marco-MiniLM-L-6-v2"
LOCAL_EMBEDDER = "fastembed:snowflake/snowflake-arctic-embed-xs"
QWEN_RERANKER = "openvino:qwen3-rr"
QWEN_EMBEDDER = "openvino:qwen3-emb"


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

    # Fields of rank.SearchConfig that differ from their defaults.
    search: Mapping[str, Any] = field(default_factory=dict, hash=False)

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
    Arm("bm25+rerank-qwen", "retrieve", reranker=QWEN_RERANKER),
    Arm("bm25+dense-qwen", "retrieve", embedder=QWEN_EMBEDDER),
    Arm("bm25+dense-qwen+rerank-qwen", "retrieve", reranker=QWEN_RERANKER, embedder=QWEN_EMBEDDER),
    Arm("oneshot", "oneshot"),
    Arm("agent", "agent"),
    Arm("agent+rerank", "agent", reranker=LOCAL_RERANKER),
    Arm("agent+dense", "agent", embedder=LOCAL_EMBEDDER),
    Arm("agent+rerank-qwen", "agent", reranker=QWEN_RERANKER),
    Arm("agent+dense-qwen", "agent", embedder=QWEN_EMBEDDER),
    Arm("agent+dense-qwen+rerank-qwen", "agent", reranker=QWEN_RERANKER, embedder=QWEN_EMBEDDER),
    Arm("agent+entity", "agent", extra_tools=True),
    Arm("agent+ontology", "agent", extra_tools=True, terms="tools"),
    Arm("agent+terms-as-text", "agent", terms="text"),
)
ARMS = {arm.name: arm for arm in _ALL}


def variant(text: str) -> Arm:
    """An arm with other search settings, written as "agent+wide=agent,candidates=400"."""
    name, _, rest = text.partition("=")
    base, *settings = rest.split(",")
    if base not in ARMS or name in ARMS or not re.fullmatch(r"[A-Za-z0-9.+_-]+", name) or not settings:
        raise ValueError(f"{text!r} is not NEW_NAME=KNOWN_ARM,setting=value[,setting=value]")
    return replace(ARMS[base], name=name, search=dict(_setting(s) for s in settings))


def _setting(text: str) -> tuple[str, Any]:
    key, _, value = text.partition("=")
    try:
        return key, json.loads(value)
    except ValueError:
        return key, value
