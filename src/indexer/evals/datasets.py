"""Benchmark corpora as plain documents and questions. The files stay where they were downloaded.

EnterpriseRAG-Bench is MIT licensed. EnterpriseSaga states no licence: use it on this machine only, and
never write its text into the repository.
"""

from __future__ import annotations

import ast
import json
import mmap
import os
import random
import re
import tempfile
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha1, sha256
from pathlib import Path
from typing import Any

from ..models import Item

DATA_VARIABLE = "INDEXER_BENCH_DATA"
# ERB documents carry no dates. One shared date tells an agent nothing false about which is newer.
NO_DATE = datetime(2026, 1, 1, tzinfo=UTC)
ITEM_KINDS = {"slack": "message", "linear": "issue", "jira": "issue", "github": "pull_request"}


class DatasetError(Exception):
    """The files are missing or are not the ones this benchmark was set up with."""


@dataclass(frozen=True, slots=True)
class Stored:
    """Text kept in a file."""

    view: mmap.mmap
    start: int
    size: int

    def read(self) -> str:
        return self.view[self.start : self.start + self.size].decode()


@dataclass(frozen=True, slots=True)
class Doc:
    id: str
    source: str
    channel: str | None  # the container the dataset names, if any
    title: str
    text: str | Stored
    created: datetime

    @property
    def body(self) -> str:
        return self.text if isinstance(self.text, str) else self.text.read()


@dataclass(frozen=True)
class Question:
    id: str
    type: str
    text: str
    answer: str
    facts: tuple[str, ...]
    gold: tuple[frozenset[str], ...]  # each set is enough on its own; empty if no document is
    answerable: bool = True
    disputed: bool = False  # others' runs repeatedly changed this question's gold documents


@dataclass(frozen=True)
class Dataset:
    name: str
    questions: list[Question]
    docs: list[Doc]
    dev: frozenset[str]
    sealed: frozenset[str]
    prompts: dict[str, str]  # the published judge prompts
    notes: tuple[str, ...] = ()


def data_root(path: Path | str | None) -> Path:
    found = path or os.environ.get(DATA_VARIABLE)
    if not found:
        raise DatasetError(f"Say where the benchmark files are, with --data or {DATA_VARIABLE}.")
    if not Path(found).is_dir():
        raise DatasetError(f"No folder at {found}")
    return Path(found)


def in_repository(folder: Path) -> bool:
    """Dataset text must never reach a repository, so folders that hold it are checked first."""
    place = folder.resolve()
    return any((parent / ".git").exists() for parent in (place, *place.parents))


def item_id(source: str, doc_id: str) -> str:
    """Stable, and says nothing about the document's name or place."""
    return f"{source}:d{sha1(doc_id.encode()).hexdigest()[:14]}"


def to_item(doc: Doc, container_id: str) -> Item:
    kind = ITEM_KINDS.get(doc.source, "document")
    return Item(
        item_id(doc.source, doc.id),
        doc.source,
        container_id,
        kind,
        doc.title,
        doc.body,
        doc.created,
        doc.created,
    )


def split_ids(
    questions: Iterable[Question], dev: int, seed: int = 2026
) -> tuple[frozenset[str], frozenset[str]]:
    """Development and sealed ids, with each question type in proportion."""
    by_type: dict[str, list[str]] = defaultdict(list)
    for q in questions:
        by_type[q.type].append(q.id)
    total = sum(map(len, by_type.values()))
    chosen: list[str] = []
    for kind, ids in sorted(by_type.items()):
        chosen += random.Random(f"{seed}/{kind}").sample(sorted(ids), round(len(ids) * dev / total))
    every = {i for ids in by_type.values() for i in ids}
    return frozenset(chosen), frozenset(every - set(chosen))


def fingerprint(ids: Iterable[str]) -> str:
    return sha256("\n".join(sorted(ids)).encode()).hexdigest()


def corpus_fingerprint(docs: Iterable[Doc]) -> str:
    """Changes with any document's text, not only with the choice of documents."""
    return fingerprint(sha256(f"{d.id}\0{d.title}\0{d.body}".encode()).hexdigest() for d in docs)


def check_split(name: str, dev: Iterable[str], expected: str) -> None:
    if fingerprint(dev) != expected:
        raise DatasetError(
            f"The {name} development questions differ from the split fixed before the first run"
        )


def pick_documents(
    every: Iterable[str],
    questions: Sequence[Question],
    ranked: Mapping[str, Sequence[str]],
    hard: int,
    background: int | None,
    seed: int,
) -> set[str]:
    """Gold, the documents BM25 confuses with it, and random others. background=None keeps everything.

    Without the hard ones a subset is far too easy: BM25 recall@10 went from 33 to 69 (docs/research/06).
    """
    known = set(every)
    if background is None:
        return known
    keep = {d for q in questions for s in q.gold for d in s}
    keep |= {d for q in questions for d in ranked.get(q.id, ())[:hard]}
    rest = sorted(known - keep)
    return keep | set(random.Random(seed).sample(rest, min(background, len(rest))))


def question_to_json(q: Question) -> dict[str, Any]:
    return asdict(q) | {"gold": [sorted(s) for s in q.gold]}


def question_from_json(data: dict[str, Any]) -> Question:
    return Question(**data | {"facts": tuple(data["facts"]), "gold": tuple(map(frozenset, data["gold"]))})


# --- EnterpriseRAG-Bench --------------------------------------------------------------------------

ERB_DEV = 200
ERB_SPLIT = "a5c55b506f5c77390ff0439a9cbad7dfdd1f5bc86a87ed09a38e1d3aadea4d15"


def clean_gmail(text: str) -> str:
    """Most Gmail documents are the text of a Python list of messages. literal_eval runs no code."""
    if text.startswith("["):
        try:
            parts = ast.literal_eval(text)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            return text
        if isinstance(parts, list) and all(isinstance(p, str) for p in parts):
            return "\n\n---\n\n".join(parts)
    return text


def _mail_date(text: str) -> datetime | None:
    found = re.search(r"^Date: *(.+?)\s*$", text[:2000], re.MULTILINE)
    try:
        at = parsedate_to_datetime(found[1]) if found else None
    except ValueError:
        return None
    return at and (at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC))


def erb_doc(id: str, source: str, title: str, content: str) -> Doc:
    if source == "gmail":
        body = clean_gmail(content)
        return Doc(id, source, None, title, body, _mail_date(body) or NO_DATE)
    if source == "slack":
        return Doc(id, source, title, f"#{title}", content, NO_DATE)
    return Doc(id, source, None, title, content, NO_DATE)


def load_erb(root: Path, hard: int = 20, background: int | None = 4000, seed: int = 7) -> Dataset:
    from .prompts import ERB_CORRECTNESS, ERB_FACT

    db = _duckdb()
    disputed = json.loads((root / "erb-leaderboard/label_disputes.json").read_text("utf-8"))
    rows = db.execute(
        "select question_id, question_type, question, gold_answer, answer_facts, expected_doc_ids "
        "from read_parquet(?) order by 1",
        [str(root / "erb/questions/test.parquet")],
    ).fetchall()
    questions = [
        Question(
            id,
            kind,
            text,
            answer,
            tuple(facts),
            (frozenset(gold),) if gold else (),
            kind != "info_not_found",
            id in disputed,
        )
        for id, kind, text, answer, facts, gold in rows
    ]
    documents = str(root / "erb/documents/test.parquet")
    ranked = json.loads((root / "erb/bm25_top100.json").read_text("utf-8"))
    every = [
        id for (id,) in db.execute("select distinct doc_id from read_parquet(?)", [documents]).fetchall()
    ]
    keep = pick_documents(every, questions, ranked, hard, background, seed)
    # Four ids appear twice; the shorter text is dropped so that every build agrees.
    found = db.execute(
        "select doc_id, any_value(source_type), max_by(title, length(content)), "
        "max_by(content, length(content)) from read_parquet(?) "
        "where doc_id in (select unnest(?)) group by 1 order by 1",
        [documents, sorted(keep)],
    ).fetchall()
    dev, sealed = split_ids(questions, ERB_DEV)
    check_split("EnterpriseRAG-Bench", dev, ERB_SPLIT)
    return Dataset(
        "enterpriserag-bench",
        questions,
        [erb_doc(*row) for row in found],
        dev,
        sealed,
        {"correctness": ERB_CORRECTNESS, "fact": ERB_FACT},
        (
            "Every document except email carries the same date, because the dataset has none.",
            "Only Slack channels come from the dataset. Other containers are topics from titles.",
        ),
    )


# --- EnterpriseSaga -------------------------------------------------------------------------------

SAGA_SPLIT = "cb57ad7326283eae3515c95ecc448f499b84242bbfa2992f28ec7f398df4ccaa"
_FIELD = r"^{}: *(.+?)\s*$"


def _field(text: str, *names: str) -> str | None:
    for name in names:
        if found := re.search(_FIELD.format(name), text[:4000], re.MULTILINE):
            return found[1]
    return None


def _iso(text: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
    return at and (at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC))


def saga_doc(path: str, source: str, text: str) -> Doc:
    parts = path.split("/")
    name = parts[-1].split(".")[0]
    if source == "slack":
        return Doc(path, source, parts[2], f"#{parts[2]} {name}", text, _iso(name) or NO_DATE)
    if source == "email":
        return Doc(
            path, source, None, _field(text, "Subject") or "(no subject)", text, _mail_date(text) or NO_DATE
        )
    space = _field(text, "spaceId")
    title = _field(text, "title", "name", "Name", "summary", "Subject") or f"{parts[2]} {name}"
    at = _iso(
        _field(
            text,
            "updated_at",
            "updatedAt",
            "updated",
            "LastModifiedDate",
            "created_at",
            "createdAt",
            "created",
            "CreatedDate",
        )
    )
    return Doc(path, source, f"space {space}" if space else None, title[:200], text, at or NO_DATE)


def saga_question(question: dict[str, Any], answer: dict[str, Any]) -> Question:
    id = question["question_id"]
    return Question(
        id,
        id.split("/")[0],
        question["question"],
        answer["answer"],
        tuple(f["text"] for f in answer["answer_subfacts"]),
        tuple(map(frozenset, answer["known_sufficient_file_sets"])),
    )


def load_saga(root: Path, subset: str = "S") -> Dataset:
    """S has the documents for the 150 development questions, M for all 580 open ones, full has all 809,170.

    The blind split is never read.
    """
    if subset not in ("S", "M", "full"):
        raise DatasetError("The Saga subset must be S, M or full")
    folder = root / "saga"

    def lines(name: str) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (folder / "open" / name).read_text("utf-8").splitlines()]

    answers = {a["question_id"]: a for a in lines("open-reference-answers.jsonl")}
    dev = frozenset(json.loads((folder / "subset_S_questions.json").read_text("utf-8")))
    check_split("EnterpriseSaga", dev, SAGA_SPLIT)
    chosen = "M" if subset == "full" else subset
    inside = set(json.loads((folder / f"subset_{chosen}_questions.json").read_text("utf-8")))
    questions = [
        saga_question(q, answers[q["question_id"]])
        for q in lines("open-questions.jsonl")
        if q["question_id"] in inside
    ]
    file = "corpus_norm.parquet" if subset == "full" else f"subset_{subset}.parquet"
    order = "" if subset == "full" else " order by 1"
    rows = _duckdb().execute(f"select path, source, text from read_parquet(?){order}", [str(folder / file)])
    if subset == "full":
        docs = _stored(saga_doc(*row) for row in _rows(rows))
    else:
        docs = [saga_doc(*row) for row in rows.fetchall()]
    published = json.loads((folder / "open/open-evaluation-protocol.json").read_text("utf-8"))["prompts"]
    return Dataset(
        f"enterprisesaga-{subset}",
        questions,
        docs,
        dev,
        frozenset(q.id for q in questions) - dev,
        {"correctness": published["correctness"], "fact": published["answer_subfact_coverage"]},
        ("EnterpriseSaga states no licence. This file holds measurements only, not its text.",),
    )


def _rows(found: Any) -> Iterator[tuple[Any, ...]]:
    while some := found.fetchmany(2_000):
        yield from some


def _stored(docs: Iterable[Doc]) -> list[Doc]:
    """The same documents with their text in a temporary file, for a corpus larger than free memory."""
    file = tempfile.TemporaryFile(prefix="indexer-eval-")  # noqa: SIM115 - lives as long as the documents
    places, end = [], 0
    for doc in docs:
        data = doc.body.encode()
        file.write(data)
        places.append((replace(doc, text=""), end, len(data)))  # lets go of the text
        end += len(data)
    file.flush()
    view = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
    return [replace(doc, text=Stored(view, start, size)) for doc, start, size in places]


def load(name: str, root: Path, options: Mapping[str, Any]) -> Dataset:
    loaders = {"erb": load_erb, "saga": load_saga}
    if name not in loaders:
        raise DatasetError(f"Unknown dataset {name!r}. Choose from: {', '.join(loaders)}")
    return loaders[name](root, **options)


def pick(questions: Iterable[Question], ids: Collection[str]) -> list[Question]:
    return [q for q in questions if q.id in ids]


def _duckdb() -> Any:
    try:
        import duckdb
    except ImportError:
        raise DatasetError("Reading the benchmark files needs duckdb: uv sync --extra evals") from None
    db = duckdb.connect()
    # Without the last setting DuckDB reads all of ERB's text, 1.3 GB in one piece, into memory at once.
    db.execute("set threads = 2; set memory_limit = '800MB'; set disable_parquet_prefetching = true")
    return db
