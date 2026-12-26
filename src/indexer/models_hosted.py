"""Voyage and Cohere embedders and rerankers over HTTP.

They send content outside the company, so each needs allow_sending_text=True. Keys come from
VOYAGE_API_KEY and COHERE_API_KEY. Request formats checked on 2026-12-26 against
docs.voyageai.com/reference and docs.cohere.com/v2/reference. Not tried with a live key.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import httpx

_RETRY_STATUSES = {429, 500, 502, 503, 504}
_MAX_WAIT_SECONDS = 30.0


class HostedModelError(RuntimeError):
    """Holds the provider and status only, never request text, response text or the key."""


class _Client:
    def __init__(self, provider: str, key_variable: str, base_url: str, allow_sending_text: bool,
                 timeout: float, attempts: int, transport: httpx.BaseTransport | None,
                 sleep: Callable[[float], None]) -> None:
        if allow_sending_text is not True:
            raise HostedModelError(f"{provider} would receive company text: set allow_sending_text=True to allow it")
        key = os.environ.get(key_variable)
        if not key:
            raise HostedModelError(f"{key_variable} is not set")
        self._provider = provider
        self._attempts = attempts
        self._sleep = sleep
        self._http = httpx.Client(base_url=base_url, timeout=timeout, transport=transport,
                                  headers={"Authorization": f"Bearer {key}"})

    def post(self, path: str, body: dict[str, Any], read: Callable[[Any], Any]) -> Any:
        """POST and pass the decoded reply to `read`. Retries rate limits, server errors and lost connections."""
        for attempt in range(1, self._attempts + 1):
            wait = 2.0 ** (attempt - 1)
            try:
                response = self._http.post(path, json=body)
            except httpx.HTTPError as exc:
                problem = type(exc).__name__
            else:
                if response.status_code == 200:
                    try:
                        return read(response.json())
                    except (ValueError, KeyError, TypeError, IndexError):
                        raise HostedModelError(f"{self._provider} sent an unexpected reply") from None
                problem = f"HTTP {response.status_code}"
                if response.status_code not in _RETRY_STATUSES:
                    break
                wait = _retry_after(response) or wait
            if attempt < self._attempts:
                self._sleep(min(wait, _MAX_WAIT_SECONDS))
        raise HostedModelError(f"{self._provider} request failed: {problem}")


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(0.0, float(response.headers["retry-after"]))
    except (KeyError, ValueError):
        return None


def _batches(texts: Sequence[str], max_texts: int, max_chars: int) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for text in texts:
        if batch and (len(batch) == max_texts or size + len(text) > max_chars):
            yield batch
            batch, size = [], 0
        batch.append(text)
        size += len(text)
    if batch:
        yield batch


def _in_order(rows: list[dict[str, Any]], value: str, count: int) -> list[Any]:
    """Replies carry an index per input. Every input must be answered exactly once."""
    found = {row["index"]: row[value] for row in rows}
    if len(rows) != count or found.keys() != set(range(count)):
        raise ValueError("reply does not match the request")
    return [found[i] for i in range(count)]


class VoyageEmbedder:
    def __init__(self, model: str = "voyage-4-large", dim: int = 1024, *, allow_sending_text: bool = False,
                 timeout: float = 30.0, attempts: int = 4, base_url: str = "https://api.voyageai.com/v1",
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._client = _Client("Voyage", "VOYAGE_API_KEY", base_url, allow_sending_text, timeout, attempts,
                               transport, sleep)
        self.model = model
        self.dim = dim
        self.name = f"voyage:{model}:{dim}"

    def documents(self, texts: Sequence[str]) -> list[list[float]]:
        # The limits are 1,000 texts and, for voyage-4-large, 120,000 tokens. Two characters per token is
        # a cautious guess for company text.
        return [vector for batch in _batches(texts, 1000, 240_000) for vector in self._embed(batch, "document")]

    def query(self, text: str) -> list[float]:
        return self._embed([text], "query")[0]

    def _embed(self, texts: list[str], input_type: str) -> list[list[float]]:
        body = {"model": self.model, "input": texts, "input_type": input_type, "output_dimension": self.dim}
        return self._client.post("/embeddings", body,
                                 lambda reply: _in_order(reply["data"], "embedding", len(texts)))


class CohereEmbedder:
    def __init__(self, model: str = "embed-v5.0-pro", dim: int = 1024, *, allow_sending_text: bool = False,
                 timeout: float = 30.0, attempts: int = 4, base_url: str = "https://api.cohere.com/v2",
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._client = _Client("Cohere", "COHERE_API_KEY", base_url, allow_sending_text, timeout, attempts,
                               transport, sleep)
        self.model = model
        self.dim = dim
        self.name = f"cohere:{model}:{dim}"

    def documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [vector for batch in _batches(texts, 96, 1_000_000)
                for vector in self._embed(batch, "search_document")]

    def query(self, text: str) -> list[float]:
        return self._embed([text], "search_query")[0]

    def _embed(self, texts: list[str], input_type: str) -> list[list[float]]:
        def read(reply: Any) -> list[list[float]]:
            vectors = reply["embeddings"]["float"]
            if len(vectors) != len(texts):
                raise ValueError("reply does not match the request")
            return vectors

        body = {"model": self.model, "texts": texts, "input_type": input_type, "output_dimension": self.dim,
                "embedding_types": ["float"]}
        return self._client.post("/embed", body, read)


class VoyageReranker:
    def __init__(self, model: str = "rerank-3", *, allow_sending_text: bool = False,
                 timeout: float = 10.0, attempts: int = 2, base_url: str = "https://api.voyageai.com/v1",
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._client = _Client("Voyage", "VOYAGE_API_KEY", base_url, allow_sending_text, timeout, attempts,
                               transport, sleep)
        self.model = model
        self.name = f"voyage:{model}"

    def scores(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        body = {"model": self.model, "query": query, "documents": list(texts)}
        return self._client.post("/rerank", body,
                                 lambda reply: _in_order(reply["data"], "relevance_score", len(texts)))


class CohereReranker:
    def __init__(self, model: str = "rerank-v5.0-pro", *, allow_sending_text: bool = False,
                 timeout: float = 10.0, attempts: int = 2, base_url: str = "https://api.cohere.com/v2",
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._client = _Client("Cohere", "COHERE_API_KEY", base_url, allow_sending_text, timeout, attempts,
                               transport, sleep)
        self.model = model
        self.name = f"cohere:{model}"

    def scores(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        body = {"model": self.model, "query": query, "documents": list(texts)}
        return self._client.post("/rerank", body,
                                 lambda reply: _in_order(reply["results"], "relevance_score", len(texts)))
