"""Builds an index of a benchmark corpus and runs the product's real server over it, in its own process.

Nothing here replaces a part of the product: indexer.app wires it exactly as it does for `indexer serve`.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from ..app import App, build
from ..auth import AgentTokens
from ..config import Config
from ..models import Caller, Grant
from ..ontology import Glossary, Term, load_terms, suggest_terms, term_text, terms_json
from ..ports import Embedder, Reranker
from ..store import SqliteStore
from .access import Case, Overlay, corpus_batches, reader_batches
from .arms import Arm
from .datasets import (
    Dataset,
    DatasetError,
    Doc,
    corpus_fingerprint,
    fingerprint,
    in_repository,
    to_item,
)
from .mcp_client import wait_until_ready

MODELS_VARIABLE = "INDEXER_BENCH_MODELS"
# Real limits hide access that was not rechecked for hours. A benchmark's access never changes, and a run
# may take days.
NEVER_STALE = timedelta(days=3650)
EVERYTHING = Grant(private=True)  # every synthetic container is restricted
MAX_TERMS_AS_TEXT = 200


def embedder(name: str | None) -> Embedder | None:
    if name is None:
        return None
    from ..models_local import FastEmbedEmbedder, OpenVINOEmbedder

    kind, model = _model(name)
    return FastEmbedEmbedder(model) if kind == "fastembed" else OpenVINOEmbedder(model)


def reranker(name: str | None) -> Reranker | None:
    if name is None:
        return None
    from ..models_local import FastEmbedReranker, OpenVINOReranker

    kind, model = _model(name)
    return FastEmbedReranker(model) if kind == "fastembed" else OpenVINOReranker(model)


def _model(name: str) -> tuple[str, str]:
    """ "fastembed:<model>", or "openvino:<folder>" inside the folder that INDEXER_BENCH_MODELS names."""
    kind, _, model = name.partition(":")
    if kind == "fastembed":
        return kind, model
    if kind != "openvino":
        raise ValueError(f"unknown model {name!r}")
    if MODELS_VARIABLE not in os.environ:
        raise DatasetError(f"Set {MODELS_VARIABLE} to the folder that holds {model}.")
    return kind, str(Path(os.environ[MODELS_VARIABLE]) / model)


def _open(home: Path, arm: Arm, port: int = 8765) -> App:
    config = replace(Config.create(home), port=port, extra_tools=arm.extra_tools, calls_per_minute=100_000)
    glossary = load_terms(home / "bench-terms.json") if arm.terms == "tools" else None
    app = build(config, embedder(arm.embedder), reranker(arm.reranker), glossary, NEVER_STALE, NEVER_STALE)
    app.searcher.config = replace(app.searcher.config, **arm.search)
    return app


def bench_terms(dataset: Dataset, overlay: Overlay) -> list[Term]:
    """Acronyms the corpus spells out. Each container gives its own terms, readable by its readers."""
    places: dict[str, list[Doc]] = {}
    for doc in dataset.docs:
        container = overlay.container_of[doc.id]
        places.setdefault(container, []).append(doc)
    now = datetime.now(UTC)
    return [
        replace(term, approved_by="benchmark", approved_at=now)
        for container, docs in sorted(places.items())
        for term in suggest_terms([to_item(d, container) for d in docs])
    ]


# A change to any of these changes what an index holds, so an index built before it is not reused.
_INDEX_MODULES = (
    "chunking",
    "claims",
    "dense",
    "identity",
    "knowledge",
    "lexical",
    "models",
    "models_local",
    "ontology",
    "store",
)


def _index_code() -> str:
    source = Path(__file__).parents[1]
    texts = [(source / f"{name}.py").read_text("utf-8") for name in _INDEX_MODULES]
    return sha256("\0".join(texts).encode()).hexdigest()


class Index:
    """One corpus, indexed once per embedding model."""

    def __init__(self, folder: Path, dataset: Dataset, overlay: Overlay) -> None:
        self._folder, self._dataset, self._overlay = folder, dataset, overlay

    def home(self, arm: Arm) -> Path:
        return self._folder / (re.sub(r"[^a-z0-9]+", "-", arm.embedder.lower()) if arm.embedder else "bm25")

    def build(self, arm: Arm) -> bool:
        """Index the corpus for this arm. False if it already was."""
        home = self.home(arm)
        if in_repository(home):
            raise DatasetError("An index holds dataset text. Choose a folder outside any repository.")
        contents = {
            "dataset": self._dataset.name,
            "documents": len(self._dataset.docs),
            "corpus": corpus_fingerprint(self._dataset.docs),
            "places": fingerprint(f"{id} {c}" for id, c in self._overlay.container_of.items()),
            "code": _index_code(),
        }
        done = home / "built.json"
        if done.exists():
            saved = json.loads(done.read_text("utf-8"))
            complete = saved.pop("complete")
            if differs := sorted(k for k in contents if saved.get(k) != contents[k]):
                what = "corpus indexed by other code" if differs == ["code"] else "different corpus"
                raise DatasetError(f"{home} holds a {what} ({', '.join(differs)}). Use another folder.")
            if complete:
                return False
        home.mkdir(parents=True, exist_ok=True)
        done.write_text(json.dumps(contents | {"complete": False}), "utf-8")
        app = _open(home, replace(arm, terms="none"))
        try:
            for batch in corpus_batches(self._dataset.docs, self._overlay):
                app.store.apply(batch)
                if app.store.rejected:
                    raise RuntimeError(f"the store rejected {len(app.store.rejected)} documents")
            while app.embed_pending and app.embed_pending(2000):
                pass
        finally:
            app.close()
        (home / "bench-terms.json").write_text(terms_json(bench_terms(self._dataset, self._overlay)), "utf-8")
        done.write_text(json.dumps(contents | {"complete": True}), "utf-8")
        return True

    @contextmanager
    def serve(self, arm: Arm, cases: Sequence[Case]) -> Iterator[Running]:
        """The server for one arm, readable by exactly these cases' people, ready before this returns."""
        self.build(arm)
        home, port = self.home(arm), _free_port()
        with _only_user(home):
            tokens, texts = self._admit(home, arm, cases)
            command = [
                sys.executable,
                "-m",
                "indexer.evals.product",
                str(home),
                json.dumps(arm.to_json()),
                str(port),
            ]
            with (home / "server.log").open("ab") as log:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            try:
                running = Running(f"http://127.0.0.1:{port}/mcp", tokens, texts)
                wait_until_ready(
                    running.url, next(iter(tokens.values())), arm.tools, alive=lambda: process.poll() is None
                )
                yield running
            finally:
                process.terminate()
                process.wait(30)

    def _admit(self, home: Path, arm: Arm, cases: Sequence[Case]) -> tuple[dict[str, str], dict[str, str]]:
        app = _open(home, replace(arm, reranker=None, terms="none"))
        try:
            store, texts = app.store, {}
            for batch in reader_batches(self._overlay, cases):
                store.apply(batch)
                store.record_sync(batch.source, batch.observed_at)
            people = {c.key: _person(store, c) for c in cases}
            issuer = AgentTokens(app.config.db_path, app.config.server_id)
            tokens = {
                c.key: issuer.issue(people[c.key], "benchmark", EVERYTHING, timedelta(days=30))[1]
                for c in cases
            }
            self._check_access(store, cases, people)
            if arm.terms == "text":
                glossary = load_terms(home / "bench-terms.json")
                texts = {key: _terms_text(glossary, store, person) for key, person in people.items()}
            return tokens, texts
        finally:
            app.close()

    def _check_access(self, store: SqliteStore, cases: Sequence[Case], people: dict[str, str]) -> None:
        """The product must resolve exactly the access the overlay meant, or every score is meaningless."""
        for case in cases:
            got = store.resolve_scope(Caller(people[case.key], EVERYTHING)).containers
            if got != self._overlay.readable(case):
                raise RuntimeError(
                    f"{case.key}: the store grants {len(got)} containers, "
                    f"expected {len(self._overlay.readable(case))}"
                )


@dataclass(frozen=True)
class Running:
    url: str
    tokens: dict[str, str]
    texts: dict[str, str]

    def token(self, case: Case) -> str:
        return self.tokens[case.key]

    def terms_text(self, case: Case) -> str:
        return self.texts[case.key]


def _person(store: SqliteStore, case: Case) -> str:
    return store.person_for_email(case.email) or store.add_person(f"Reader {case.person}", case.email)


def _terms_text(glossary: Glossary, store: SqliteStore, person: str) -> str:
    """The facts the tools would serve, as prose. Terms spelled out in many containers appear once."""
    visible = glossary.visible(store.resolve_scope(Caller(person, EVERYTHING)), store)
    once = {term.name.lower(): term for term in reversed(visible)}
    return "\n\n".join(term_text(t) for _, t in sorted(once.items())[:MAX_TERMS_AS_TEXT])


@contextmanager
def _only_user(home: Path) -> Iterator[None]:
    """Two runs on one index would overwrite each other's readers. The lock ends with the process."""
    with closing(sqlite3.connect(home / "bench-lock.db", timeout=0, isolation_level=None)) as db:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise RuntimeError(f"Another benchmark run is using {home}") from None
        yield


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> None:
    import uvicorn

    home, arm, port = sys.argv[1:]
    app = _open(Path(home), Arm(**json.loads(arm)), int(port))
    try:
        uvicorn.run(
            app.http(AgentTokens(app.config.db_path, app.config.server_id)),
            host="127.0.0.1",
            port=int(port),
            log_level="warning",
        )
    finally:
        app.close()


if __name__ == "__main__":
    main()
