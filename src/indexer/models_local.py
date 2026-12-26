"""Embedders and rerankers that run on this machine. Text never leaves it.

fastembed comes with the "local-models" extra. The Qwen3 models need openvino-genai, installed
separately, and a downloaded OpenVINO model folder. Packages are imported when a model is created.
"""
from __future__ import annotations

from collections.abc import Sequence
from importlib import import_module
from pathlib import Path
from typing import Any

QUERY_TASK = "Given a question about a company's work, retrieve passages that answer it"

# Chat format from the Qwen3-Reranker model card.
_RERANK_BEFORE = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and the "
    'Instruct provided. Note that the answer can only be "yes" or "no".<|im_end|>\n<|im_start|>user\n')
_RERANK_AFTER = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"


class LocalModelUnavailable(RuntimeError):
    pass


def _load(module: str, package: str) -> Any:
    try:
        return import_module(module)
    except ImportError as exc:
        raise LocalModelUnavailable(f"install {package} to use this model") from exc


def _folder(path: str | Path) -> Path:
    folder = Path(path)
    if not folder.is_dir():
        raise LocalModelUnavailable(f"model folder not found: {folder}")
    return folder


class FastEmbedEmbedder:
    """ONNX models on the CPU. The model is downloaded on first use."""

    def __init__(self, model: str = "snowflake/snowflake-arctic-embed-xs", *, query_prefix: str | None = None,
                 cache_dir: str | None = None, threads: int | None = None, batch_size: int = 16) -> None:
        fastembed = _load("fastembed", "indexer[local-models]")
        self._model = fastembed.TextEmbedding(model, cache_dir=cache_dir, threads=threads)
        self._query_prefix = query_prefix
        self._batch_size = batch_size
        self.dim = int(self._model.embedding_size)
        self.name = f"fastembed:{model}"

    def documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = self._model.passage_embed(list(texts), batch_size=self._batch_size)
        return [vector.tolist() for vector in vectors]

    def query(self, text: str) -> list[float]:
        if self._query_prefix is not None:
            return next(iter(self._model.embed([self._query_prefix + text]))).tolist()
        return next(iter(self._model.query_embed(text))).tolist()


class FastEmbedReranker:
    def __init__(self, model: str = "Xenova/ms-marco-MiniLM-L-6-v2", *, cache_dir: str | None = None,
                 threads: int | None = None, batch_size: int = 16) -> None:
        cross_encoder = _load("fastembed.rerank.cross_encoder", "indexer[local-models]")
        self._model = cross_encoder.TextCrossEncoder(model, cache_dir=cache_dir, threads=threads)
        self._batch_size = batch_size
        self.name = f"fastembed:{model}"

    def scores(self, query: str, texts: Sequence[str]) -> list[float]:
        return [float(score) for score in self._model.rerank(query, list(texts), batch_size=self._batch_size)]


class OpenVINOEmbedder:
    """Qwen3-Embedding on Intel, from a folder such as OpenVINO/Qwen3-Embedding-0.6B-int8-ov."""

    def __init__(self, folder: str | Path, *, device: str = "GPU", max_length: int = 1024,
                 batch_size: int = 8, task: str = QUERY_TASK) -> None:
        path = _folder(folder)
        genai = _load("openvino_genai", "openvino-genai")
        config = genai.TextEmbeddingPipeline.Config()
        config.pooling_type = genai.TextEmbeddingPipeline.PoolingType.LAST_TOKEN
        config.padding_side = "left"
        config.normalize = True
        config.max_length = max_length
        config.query_instruction = f"Instruct: {task}\nQuery:"
        self._pipeline = genai.TextEmbeddingPipeline(str(path), device, config)
        self._batch_size = batch_size
        self.dim = len(self._pipeline.embed_query("dimension check"))
        self.name = f"openvino:{path.name}:{max_length}"

    def documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            vectors += self._pipeline.embed_documents(list(texts[start:start + self._batch_size]))
        return vectors

    def query(self, text: str) -> list[float]:
        return self._pipeline.embed_query(text)


class OpenVINOReranker:
    """Qwen3-Reranker on Intel, from a folder such as OpenVINO/Qwen3-Reranker-0.6B-int8-ov."""

    def __init__(self, folder: str | Path, *, device: str = "GPU", max_length: int = 2048,
                 batch_size: int = 8, max_chars: int = 1800, task: str = QUERY_TASK) -> None:
        path = _folder(folder)
        genai = _load("openvino_genai", "openvino-genai")
        config = genai.TextRerankPipeline.Config()
        config.top_n = batch_size
        config.max_length = max_length
        config.padding_side = "left"
        self._pipeline = genai.TextRerankPipeline(str(path), device, config)
        self._batch_size = batch_size
        self._max_chars = max_chars
        self._task = task
        self.name = f"openvino:{path.name}"

    def scores(self, query: str, texts: Sequence[str]) -> list[float]:
        question = f"{_RERANK_BEFORE}<Instruct>: {self._task}\n<Query>: {query}\n"
        # Cut here, not by max_length, which would drop the closing part that the model answers after.
        documents = [f"<Document>: {text[:self._max_chars]}{_RERANK_AFTER}" for text in texts]
        scores = [float("nan")] * len(documents)
        for start in range(0, len(documents), self._batch_size):
            for index, score in self._pipeline.rerank(question, documents[start:start + self._batch_size]):
                scores[start + index] = float(score)
        return scores
