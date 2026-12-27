"""Embedders and rerankers that run on this machine. Text never leaves it.

The "local-models" extra has the packages for fastembed and ettin. The Qwen3 models need openvino-genai,
installed separately, and a downloaded OpenVINO model folder. Packages are imported when a model is used.
"""
from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Sequence
from hashlib import file_digest
from importlib import import_module
from pathlib import Path
from threading import Lock
from typing import Any

import httpx
import numpy as np

log = logging.getLogger(__name__)

QUERY_TASK = "Given a question about a company's work, retrieve passages that answer it"

# From the model card, for queries only. FastEmbed does not add it.
_ARCTIC_QUERY = "Represent this sentence for searching relevant passages: "
_ARCTIC = tuple(f"snowflake/snowflake-arctic-embed-{size}" for size in ("xs", "s", "m", "m-long", "l"))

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
        self._query_prefix = _ARCTIC_QUERY if query_prefix is None and model in _ARCTIC else query_prefix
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


ETTIN = "cross-encoder/ettin-reranker-150m-v1"      # Apache-2.0
ETTIN_REVISION = "025501c4e0f9bbeb4c5b198318e0089ff061cc14"
ETTIN_FILES = {     # sha256
    "tokenizer.json": "28c5e078e4c52aa37cf0e6de1a212878f3dbd58dd1c70466298efe0b6b86db35",
    "2_Dense/model.safetensors": "bc39a6bdfd371a47a08fbf84781bc7224b846ec0e15213b560d2abbbfb323b75",
    "3_LayerNorm/model.safetensors": "a119c63bd3b89934c89f2394e2278014e663e01625dc322c603ddbf24b10325c",
    "4_Dense/model.safetensors": "cececab2925f12c9c7541d5d438202a6eec4b503658e0e64790f2d0414ede6a8",
    "openvino/openvino_model_qint8_quantized.xml":
        "ae1efe2b4dcadda141a1a268b4daf1fea1a68f88ebab40bce0fb73c013a28012",
    "openvino/openvino_model_qint8_quantized.bin":
        "71b6b9d3b3f03b881f2afe9a95344c615a39f2c6c6f95a2062af6538cfaee753",
}
_ETTIN_PAD = 50283


class EttinReranker:
    """ettin-reranker-150m on an Intel GPU, or on the CPU. Runs no code from the model's folder.

    The model loads at the first call, because most commands build the search but never use it. One
    call runs at a time.
    """

    def __init__(self, folder: str | Path, *, max_length: int = 2048, batch_size: int = 10) -> None:
        self.name = "ettin-reranker-150m-v1"
        self.device: str | None = None      # known once loaded
        self._folder = Path(folder)
        self._max_length = max_length
        self._batch_size = batch_size
        self._lock = Lock()
        self._problem: LocalModelUnavailable | None = None

    def load(self) -> None:
        """Raises LocalModelUnavailable, also at later calls: a broken setup stays off until a restart."""
        with self._lock:
            self._load()

    def _load(self) -> None:
        if self._problem:
            raise self._problem
        if self.device:
            return
        try:
            openvino = _load("openvino", "indexer[local-models]")
            tokenizers = _load("tokenizers", "indexer[local-models]")
            for name in ETTIN_FILES:
                if not _is_pinned(self._folder / name, name):
                    raise LocalModelUnavailable(f"{self._folder / name} is missing or not the expected "
                                                "version. Run `indexer download-reranker`")
            self._tokenizer = tokenizers.Tokenizer.from_file(str(self._folder / "tokenizer.json"))
            self._tokenizer.no_padding()
            self._tokenizer.enable_truncation(self._max_length)
            self._dense, self._norm, self._out = (
                _tensors(self._folder / part / "model.safetensors")
                for part in ("2_Dense", "3_LayerNorm", "4_Dense"))
            self._encoder, self.device = self._compile(openvino.Core())
        except LocalModelUnavailable as exc:
            self._problem = exc
            raise
        except Exception as exc:
            self._problem = LocalModelUnavailable(f"the reranker could not load: {type(exc).__name__}")
            raise self._problem from exc

    def _compile(self, core: Any) -> tuple[Any, str]:
        path = str(self._folder / "openvino/openvino_model_qint8_quantized.xml")
        options = {"PERFORMANCE_HINT": "LATENCY"}
        if any(device.startswith("GPU") for device in core.available_devices):
            try:
                return core.compile_model(path, "GPU", options), "GPU"
            except Exception as exc:
                log.warning("the reranker cannot use the GPU (%s), so it runs on the CPU", type(exc).__name__)
        return core.compile_model(path, "CPU", options), "CPU"

    def scores(self, query: str, texts: Sequence[str]) -> list[float]:
        with self._lock:
            self._load()
            ids = [e.ids for e in self._tokenizer.encode_batch([(query, text) for text in texts])]
            scores = np.zeros(len(ids))
            # Similar lengths together, because each batch is padded to its longest text.
            order = sorted(range(len(ids)), key=lambda i: len(ids[i]))
            for start in range(0, len(order), self._batch_size):
                some = order[start:start + self._batch_size]
                scores[some] = self._batch([ids[i] for i in some])
            return scores.tolist()

    def _batch(self, ids: list[list[int]]) -> np.ndarray:
        # Few different lengths, because the GPU prepares itself again for each new one.
        length = min(math.ceil(max(map(len, ids)) / 32) * 32, self._max_length)
        tokens = np.full((len(ids), length), _ETTIN_PAD, "int64")
        mask = np.zeros_like(tokens)
        for row, some in enumerate(ids):
            tokens[row, :len(some)] = some
            mask[row, :len(some)] = 1
        first = self._encoder({"input_ids": tokens, "attention_mask": mask})[0][:, 0]
        # The model's own last layers, which its OpenVINO file leaves out.
        h = first @ self._dense["weight"].T
        h = h * 0.5 * (1 + _erf(h / math.sqrt(2)))
        h = (h - h.mean(1, keepdims=True)) / np.sqrt(h.var(1, keepdims=True) + 1e-5)
        h = h * self._norm["weight"] + self._norm["bias"]
        return (h @ self._out["weight"].T + self._out["bias"])[:, 0]


_erf = np.vectorize(math.erf, otypes=["f4"])


def _tensors(path: Path) -> dict[str, np.ndarray]:
    """The arrays in a safetensors file, by the last part of their name."""
    data = path.read_bytes()
    start = 8 + int.from_bytes(data[:8], "little")
    found = {}
    for name, about in json.loads(data[8:start]).items():
        if name != "__metadata__":
            first, end = about["data_offsets"]
            kind = {"F32": "<f4", "F16": "<f2"}[about["dtype"]]
            array = np.frombuffer(data[start + first:start + end], kind).reshape(about["shape"])
            found[name.rpartition(".")[2]] = array.astype("f4")
    return found


def _is_pinned(path: Path, name: str) -> bool:
    try:
        with path.open("rb") as file:
            return file_digest(file, "sha256").hexdigest() == ETTIN_FILES[name]
    except FileNotFoundError:
        return False


def download_ettin(folder: Path, client: httpx.Client | None = None) -> None:
    """Fetch the pinned files from Hugging Face, 150 MB. Files already there are kept."""
    with client or httpx.Client(follow_redirects=True, timeout=60) as http:
        for name in ETTIN_FILES:
            path = folder / name
            if _is_pinned(path, name):
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            part = path.with_suffix(".part")
            try:
                url = f"https://huggingface.co/{ETTIN}/resolve/{ETTIN_REVISION}/{name}"
                with http.stream("GET", url) as reply, part.open("wb") as file:
                    reply.raise_for_status()
                    for data in reply.iter_bytes():
                        file.write(data)
                if not _is_pinned(part, name):
                    raise LocalModelUnavailable(f"{name} is not the expected file, so it was not kept")
                os.replace(part, path)
            except httpx.HTTPError as exc:
                raise LocalModelUnavailable(f"could not download {name}: {type(exc).__name__}") from exc
            finally:
                part.unlink(missing_ok=True)
