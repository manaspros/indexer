"""Hosted adapters run against a local HTTP server, local ones against stand-ins for their packages."""
import json
import logging
import math
import struct
import subprocess
import sys
import threading
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import ModuleType, SimpleNamespace

import httpx
import numpy as np
import pytest

from indexer import models_hosted, models_local
from indexer.models_hosted import (
    CohereEmbedder,
    CohereReranker,
    HostedModelError,
    VoyageEmbedder,
    VoyageReranker,
)
from indexer.models_local import (
    EttinReranker,
    FastEmbedEmbedder,
    FastEmbedReranker,
    LocalModelUnavailable,
    OpenVINOEmbedder,
    OpenVINOReranker,
)

HOSTED = [VoyageEmbedder, CohereEmbedder, VoyageReranker, CohereReranker]
KEY = "sk-test-secret"


def answer(path, body):
    """What the services return, following the examples in their API references."""
    if path.endswith("/embeddings"):
        rows = [{"object": "embedding", "embedding": [float(len(t)), 1.0], "index": i}
                for i, t in enumerate(body["input"])]
        return {"object": "list", "data": rows[::-1], "model": body["model"], "usage": {"total_tokens": 8}}
    if path.endswith("/embed"):
        return {"id": "1", "embeddings": {"float": [[float(len(t)), 1.0] for t in body["texts"]]}}
    rows = [{"index": i, "relevance_score": len(text) / 100} for i, text in enumerate(body["documents"])]
    rows.sort(key=lambda row: -row["relevance_score"])
    return {"object": "list", "data": rows} if "voyage" in path else {"id": "1", "results": rows}


@pytest.fixture
def service(monkeypatch):
    """`replies` holds (status, headers, body) to send first. After that, requests are answered normally."""
    state = SimpleNamespace(requests=[], replies=[], waits=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            state.requests.append((self.path, dict(self.headers), body))
            status, headers, reply = state.replies.pop(0) if state.replies else (200, {}, None)
            data = json.dumps(answer(self.path, body)) if reply is None else reply
            self.send_response(status)
            for name, value in {**headers, "content-length": str(len(data))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data.encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("VOYAGE_API_KEY", KEY)
    monkeypatch.setenv("COHERE_API_KEY", KEY)
    monkeypatch.setattr(models_hosted.time, "sleep", state.waits.append)
    yield state
    server.shutdown()
    thread.join()
    server.server_close()


def make(cls, service, **kwargs):
    path = "/voyage" if cls in (VoyageEmbedder, VoyageReranker) else "/cohere"
    if cls in (VoyageEmbedder, CohereEmbedder):
        kwargs.setdefault("dim", 2)
    return cls(allow_sending_text=True, base_url=service.url + path, **kwargs)


def use(model):
    return model.query("hello") if hasattr(model, "query") else model.scores("hello", ["a"])


@pytest.mark.parametrize("cls", HOSTED)
def test_sending_text_must_be_allowed_explicitly(cls, service):
    with pytest.raises(HostedModelError, match="allow_sending_text"):
        cls()
    with pytest.raises(HostedModelError, match="allow_sending_text"):
        cls(allow_sending_text="false")
    assert service.requests == []


@pytest.mark.parametrize("cls", HOSTED)
def test_a_missing_key_and_plain_http_are_refused(cls, service, monkeypatch):
    with pytest.raises(HostedModelError, match="https"):
        cls(allow_sending_text=True, base_url="http://example.com")
    monkeypatch.delenv("VOYAGE_API_KEY")
    monkeypatch.delenv("COHERE_API_KEY")
    with pytest.raises(HostedModelError, match="_API_KEY is not set"):
        cls(allow_sending_text=True)


def test_voyage_embedding_request_and_order(service):
    model = make(VoyageEmbedder, service)
    assert model.documents(["a", "bbb"]) == [[1.0, 1.0], [3.0, 1.0]]    # the reply was in reverse order
    assert model.query("qq") == [2.0, 1.0]
    path, headers, body = service.requests[0]
    assert path == "/voyage/embeddings"
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert body == {"model": "voyage-4-large", "input": ["a", "bbb"], "input_type": "document",
                    "output_dimension": 2}
    assert service.requests[1][2]["input_type"] == "query"
    assert model.name == "voyage:voyage-4-large:2"


def test_cohere_embedding_request(service):
    model = make(CohereEmbedder, service)
    assert model.documents(["a", "bbb"]) == [[1.0, 1.0], [3.0, 1.0]]
    assert model.query("qq") == [2.0, 1.0]
    path, _, body = service.requests[0]
    assert path == "/cohere/embed"
    assert body == {"model": "embed-v5.0-pro", "texts": ["a", "bbb"], "input_type": "search_document",
                    "output_dimension": 2, "embedding_types": ["float"]}
    assert service.requests[1][2]["input_type"] == "search_query"


@pytest.mark.parametrize(("cls", "model"),
                         [(VoyageReranker, "rerank-3"), (CohereReranker, "rerank-v5.0-pro")])
def test_reranking_returns_scores_in_input_order(cls, model, service):
    reranker = make(cls, service)
    assert reranker.scores("q", ["a", "ccc", "bb"]) == [0.01, 0.03, 0.02]
    assert service.requests[0][0].endswith("/rerank")
    assert service.requests[0][2] == {"model": model, "query": "q", "documents": ["a", "ccc", "bb"]}
    assert reranker.scores("q", []) == []
    assert len(service.requests) == 1


def test_large_inputs_are_split(service):
    texts = ["x" * (i % 5 + 1) for i in range(200)]
    vectors = make(CohereEmbedder, service).documents(texts)
    assert [v[0] for v in vectors] == [len(t) for t in texts]
    assert [len(r[2]["texts"]) for r in service.requests] == [96, 96, 8]
    service.requests.clear()
    make(VoyageEmbedder, service).documents(["x" * 100_000] * 5)
    assert [len(r[2]["input"]) for r in service.requests] == [2, 2, 1]


@pytest.mark.parametrize("cls", HOSTED)
def test_retries_then_succeeds(cls, service):
    service.replies = [(429, {"retry-after": "3"}, "{}")]
    use(make(cls, service))
    assert service.waits == [3.0]
    assert len(service.requests) == 2


def test_waits_are_bounded(service):
    service.replies = [(503, {"retry-after": "9999"}, ""), (500, {"retry-after": "soon"}, ""), (502, {}, "")]
    use(make(VoyageEmbedder, service))
    assert service.waits == [30.0, 2.0, 4.0]


@pytest.mark.parametrize("cls", HOSTED)
def test_errors_never_show_the_key_or_any_text(cls, service, caplog):
    leaky = json.dumps({"message": f"bad key {KEY} for text: hello"})
    model = make(cls, service, attempts=2)
    with caplog.at_level(logging.DEBUG):
        for replies, problem in (([(401, {}, leaky)], "HTTP 401"), ([(500, {}, leaky)] * 2, "HTTP 500"),
                                 ([(200, {}, leaky)], "unexpected"), ([(200, {}, "<html>")], "unexpected")):
            service.replies = list(replies)
            with pytest.raises(HostedModelError, match=problem) as caught:
                use(model)
            assert KEY not in str(caught.value) and "hello" not in str(caught.value)
            assert caught.value.__cause__ is None
    assert KEY not in caplog.text and "hello" not in caplog.text
    assert KEY not in repr(model) + repr(vars(model))


def test_client_errors_are_not_retried(service):
    service.replies = [(400, {}, "{}")]
    with pytest.raises(HostedModelError):
        use(make(VoyageEmbedder, service))
    assert len(service.requests) == 1


def test_a_lost_connection_is_reported(service):
    model = make(VoyageReranker, service, attempts=1)
    model._client._http.base_url = "http://127.0.0.1:1"
    with pytest.raises(HostedModelError, match="ConnectError"):
        use(model)


@pytest.mark.parametrize("rows", [
    [{"index": 0, "relevance_score": 1}],
    [{"index": 0, "relevance_score": 1}, {"index": 0, "relevance_score": 1}],
    [{"index": 0, "relevance_score": 1}, {"index": 7, "relevance_score": 1}],
])
def test_replies_that_miss_an_input_are_refused(rows, service):
    service.replies = [(200, {}, json.dumps({"data": rows}))]
    with pytest.raises(HostedModelError, match="unexpected reply"):
        make(VoyageReranker, service).scores("q", ["a", "b"])


# Local models

@pytest.mark.parametrize("create", [
    FastEmbedEmbedder, FastEmbedReranker, lambda: OpenVINOEmbedder("."), lambda: OpenVINOReranker("."),
])
def test_a_missing_package_is_explained(create, monkeypatch):
    for name in ("fastembed", "fastembed.rerank.cross_encoder", "openvino_genai"):
        monkeypatch.setitem(sys.modules, name, None)
    with pytest.raises(LocalModelUnavailable, match="install"):
        create()


def test_importing_the_adapters_loads_no_model_package():
    code = ("import sys, indexer.models_local\n"
            "names = 'fastembed', 'openvino_genai', 'openvino', 'tokenizers'\n"
            "print(*(name in sys.modules for name in names))")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert set(done.stdout.split()) == {"False"}


def test_fastembed_adapters(monkeypatch):
    calls = []

    class TextEmbedding:
        embedding_size = 2

        def __init__(self, model, cache_dir, threads):
            calls.append(model)

        def passage_embed(self, texts, batch_size):
            return (np.array([len(text), 0.0]) for text in texts)

        def query_embed(self, text):
            return iter([np.array([len(text), 1.0])])

        def embed(self, texts):
            calls.append(texts)
            return iter([np.array([0.0, 2.0])])

    class TextCrossEncoder:
        def __init__(self, model, cache_dir, threads):
            pass

        def rerank(self, query, texts, batch_size):
            return (np.float32(len(text)) for text in texts)

    package = ModuleType("fastembed")
    package.TextEmbedding = TextEmbedding
    encoder = ModuleType("fastembed.rerank.cross_encoder")
    encoder.TextCrossEncoder = TextCrossEncoder
    monkeypatch.setitem(sys.modules, "fastembed", package)
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", encoder)

    model = FastEmbedEmbedder("m")
    assert (model.dim, model.name) == (2, "fastembed:m")
    assert model.documents(["a", "bb"]) == [[1.0, 0.0], [2.0, 0.0]]
    assert model.query("abc") == [3.0, 1.0]
    assert FastEmbedEmbedder("m", query_prefix="query: ").query("x") == [0.0, 2.0]
    assert calls[-1] == ["query: x"]
    calls.clear()
    arctic = FastEmbedEmbedder()            # FastEmbed leaves out the text that this model expects
    arctic.query("x")
    assert calls[-1] == ["Represent this sentence for searching relevant passages: x"]
    assert arctic.documents(["abc"]) == [[3.0, 0.0]]        # passages get none
    FastEmbedEmbedder(query_prefix="").query("x")
    assert calls[-1] == ["x"]
    assert FastEmbedReranker("m").scores("q", ["a", "bb"]) == [1.0, 2.0]


@pytest.fixture
def genai(monkeypatch):
    package = ModuleType("openvino_genai")

    class TextEmbeddingPipeline:
        Config = SimpleNamespace
        PoolingType = SimpleNamespace(LAST_TOKEN="last")

        def __init__(self, folder, device, config):
            package.embed_config = config

        def embed_query(self, text):
            return [1.0, 0.0, 0.0]

        def embed_documents(self, texts):
            assert len(texts) <= 8
            return [[float(len(text)), 0.0, 0.0] for text in texts]

    class TextRerankPipeline:
        Config = SimpleNamespace

        def __init__(self, folder, device, config):
            package.rerank_config = config
            package.seen = []

        def rerank(self, query, texts):
            package.seen += [query + text for text in texts]
            best_first = sorted(range(len(texts)), key=lambda i: -len(texts[i]))
            return [(i, len(texts[i]) / 1000) for i in best_first][:package.rerank_config.top_n]

    package.TextEmbeddingPipeline = TextEmbeddingPipeline
    package.TextRerankPipeline = TextRerankPipeline
    monkeypatch.setitem(sys.modules, "openvino_genai", package)
    return package


def test_openvino_embedder_follows_the_model_card(genai, tmp_path):
    model = OpenVINOEmbedder(tmp_path)
    assert model.dim == 3
    assert [v[0] for v in model.documents(["x" * i for i in range(20)])] == list(range(20))
    config = genai.embed_config
    assert (config.pooling_type, config.padding_side, config.normalize) == ("last", "left", True)
    assert config.query_instruction.startswith("Instruct: ") and config.query_instruction.endswith("\nQuery:")
    assert not hasattr(config, "embed_instruction")     # documents get no instruction


def test_openvino_reranker_keeps_input_order_and_the_closing_prompt(genai, tmp_path):
    texts = ["x" * i for i in range(1, 20)] + ["y" * 50_000]
    scores = OpenVINOReranker(tmp_path, max_chars=100).scores("why?", texts)
    assert sorted(scores[:19]) == scores[:19]
    assert len(scores) == 20 and scores[19] > scores[18]
    prompt = genai.seen[0]
    assert prompt.startswith("<|im_start|>system\nJudge whether")
    assert "<Query>: why?\n<Document>: x<|im_end|>" in prompt
    assert all(p.endswith("<think>\n\n</think>\n\n") and p.count("y") < 200 for p in genai.seen)


def test_a_missing_model_folder_is_explained(tmp_path):
    with pytest.raises(LocalModelUnavailable, match="not found"):
        models_local.OpenVINOEmbedder(tmp_path / "nope")


# ettin: the encoder is a stand-in whose output for a text depends only on its length

WIDTH = 4


def tensors(**arrays):
    """The safetensors format: a length, a JSON header, then the numbers."""
    header, data = {"__metadata__": {"format": "pt"}}, b""
    for name, array in arrays.items():
        raw = np.asarray(array, "<f4").tobytes()
        header[name.replace("_", ".")] = {"dtype": "F32", "shape": list(np.shape(array)),
                                          "data_offsets": [len(data), len(data) + len(raw)]}
        data += raw
    head = json.dumps(header).encode()
    return struct.pack("<Q", len(head)) + head + data


@pytest.fixture
def ettin(monkeypatch, tmp_path):
    """A model folder with a head that anyone can work out by hand, and the packages it needs."""
    files = {
        "tokenizer.json": b"{}",
        "2_Dense/model.safetensors": tensors(linear_weight=np.eye(WIDTH)),
        "3_LayerNorm/model.safetensors": tensors(norm_weight=np.ones(WIDTH), norm_bias=np.zeros(WIDTH)),
        "4_Dense/model.safetensors": tensors(linear_weight=[[1, 0, 0, 0]], linear_bias=[0.5]),
        "openvino/openvino_model_qint8_quantized.xml": b"<net/>",
        "openvino/openvino_model_qint8_quantized.bin": b"weights",
    }
    for name, data in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(data)
    monkeypatch.setattr(models_local, "ETTIN_FILES", {n: sha256(d).hexdigest() for n, d in files.items()})
    state = SimpleNamespace(folder=tmp_path, files=files, devices=["CPU", "GPU"], compiled=[], batches=[],
                            broken=())

    class Tokenizer:
        @staticmethod
        def from_file(path):
            return Tokenizer()

        def no_padding(self):
            pass

        def enable_truncation(self, length):
            self.length = length

        def encode_batch(self, pairs):
            return [SimpleNamespace(ids=[7] * min(len(q) + len(t), self.length)) for q, t in pairs]

    class Core:
        @property
        def available_devices(self):
            return state.devices

        def compile_model(self, path, device, options):
            state.compiled.append(device)
            if device in state.broken:
                raise RuntimeError("no memory on this device")

            def infer(inputs):
                state.batches.append(inputs["input_ids"].shape)
                lengths = inputs["attention_mask"].sum(1)
                hidden = np.zeros((*inputs["input_ids"].shape, WIDTH), "f4")
                hidden[:, 0, 0] = lengths / 100
                return [hidden]
            return infer

    for name, attribute, value in (("openvino", "Core", Core), ("tokenizers", "Tokenizer", Tokenizer)):
        package = ModuleType(name)
        setattr(package, attribute, value)
        monkeypatch.setitem(sys.modules, name, package)
    return state


def by_hand(x):
    """GELU, layer normalisation, then the first of four values plus 0.5."""
    h = [x * (1 + math.erf(x / math.sqrt(2))) / 2, 0, 0, 0]
    mean = sum(h) / 4
    return (h[0] - mean) / math.sqrt(sum((v - mean) ** 2 for v in h) / 4 + 1e-5) + 0.5


def test_ettin_scores_keep_the_input_order(ettin):
    texts = ["x" * n for n in (300, 5, 2, 90, 40, 1, 7, 33, 12, 60, 21, 3)]
    scores = EttinReranker(ettin.folder, batch_size=5).scores("why?", texts)
    assert scores == pytest.approx([by_hand((len(t) + 4) / 100) for t in texts], abs=1e-4)
    assert [rows for rows, _ in ettin.batches] == [5, 5, 2]
    assert EttinReranker(ettin.folder).scores("why?", []) == []


def test_ettin_cuts_long_texts(ettin):
    EttinReranker(ettin.folder, max_length=64).scores("why?", ["x" * 5000])
    assert ettin.batches == [(1, 64)]


def test_ettin_loads_on_first_use_and_prefers_the_gpu(ettin):
    model = EttinReranker(ettin.folder)
    assert ettin.compiled == []
    model.scores("q", ["a"])
    model.scores("q", ["b"])
    assert ettin.compiled == ["GPU"] and model.device == "GPU"


@pytest.mark.parametrize("devices, broken, tried", [
    (["CPU"], (), ["CPU"]), (["CPU", "GPU"], ("GPU",), ["GPU", "CPU"]),
    (["CPU", "GPU.0", "GPU.1"], (), ["GPU"]),
])
def test_ettin_uses_the_cpu_when_there_is_no_working_gpu(ettin, devices, broken, tried):
    ettin.devices, ettin.broken = devices, broken
    model = EttinReranker(ettin.folder)
    assert len(model.scores("q", ["a"])) == 1
    assert ettin.compiled == tried and model.device == tried[-1]


def test_ettin_refuses_files_from_another_revision(ettin):
    (ettin.folder / "tokenizer.json").write_bytes(b"changed")
    with pytest.raises(LocalModelUnavailable, match="tokenizer.json.*download-reranker"):
        EttinReranker(ettin.folder).load()
    assert ettin.compiled == []


def test_a_failed_ettin_load_is_not_repeated_at_every_search(ettin):
    ettin.broken = ("GPU", "CPU")
    model = EttinReranker(ettin.folder)
    for _ in range(3):
        with pytest.raises(LocalModelUnavailable):
            model.scores("q", ["a"])
    assert ettin.compiled == ["GPU", "CPU"]


@pytest.mark.parametrize("package", ["openvino", "tokenizers"])
def test_ettin_without_its_packages_says_what_to_install(ettin, monkeypatch, package):
    monkeypatch.setitem(sys.modules, package, None)
    with pytest.raises(LocalModelUnavailable, match="local-models"):
        EttinReranker(ettin.folder).load()


def served(files, seen):
    def handle(request):
        seen.append(str(request.url))
        name = request.url.path.split(f"/resolve/{models_local.ETTIN_REVISION}/")[1]
        return httpx.Response(200, content=files[name])
    return httpx.Client(transport=httpx.MockTransport(handle))


def test_downloading_ettin_fetches_the_pinned_revision_once(ettin, tmp_path):
    folder, seen = tmp_path / "new" / "ettin", []
    models_local.download_ettin(folder, served(ettin.files, seen))
    assert len(seen) == len(ettin.files)
    assert all("cross-encoder/ettin-reranker-150m-v1" in url for url in seen)
    assert EttinReranker(folder).scores("q", ["a"])
    models_local.download_ettin(folder, served(ettin.files, seen))
    assert len(seen) == len(ettin.files)


def test_a_download_that_is_not_the_pinned_file_is_thrown_away(ettin, tmp_path):
    folder = tmp_path / "new"
    with pytest.raises(LocalModelUnavailable, match="tokenizer.json"):
        models_local.download_ettin(folder, served(ettin.files | {"tokenizer.json": b"other"}, []))
    assert not [p for p in folder.rglob("*") if p.is_file()]
