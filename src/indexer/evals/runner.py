"""Runs arms over cases and saves each answer and each verdict as its own file, so a run can be resumed.

A call that fails is written to failures.jsonl and tried again on the next run. It never becomes a score.
Answers hold dataset text, so the run folder must be outside any repository.
"""

from __future__ import annotations

import json
import logging
import random
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from . import prompts
from .access import Case, Overlay
from .arms import Arm
from .claude import CallFailure, LimitReached, Model, Reply, Server, SetupFailure, ToolCall
from .datasets import (
    Dataset,
    Question,
    corpus_fingerprint,
    fingerprint,
    in_repository,
    item_id,
    pick,
)
from .judge import REF, Judge, cited_claims
from .machine import Load, describe
from .mcp_client import caller, ranking, read_text
from .metrics import all_evidence, ndcg, recall

log = logging.getLogger("indexer.evals")

RETRY_WAITS = (5.0, 20.0)  # before the second and third attempt at a session without tools
RANKED, HANDED = 50, 10  # documents ranked by `retrieve`, and given to the model by `oneshot`
ANSWER = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer", "refs", "not_found"],
    "properties": {
        "answer": {"type": "string", "description": "The answer, with [ref] citations"},
        "refs": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Refs of the sources that support the answer, most important first",
        },
        "not_found": {"type": "boolean"},
    },
}


class RunError(Exception):
    """The run was refused before it started."""


class Endpoint(Protocol):
    """A running search server for one arm."""

    url: str

    def token(self, case: Case) -> str: ...
    def terms_text(self, case: Case) -> str: ...


Serve = Callable[[Arm, Sequence[Case]], AbstractContextManager[Endpoint]]


@dataclass(frozen=True)
class Settings:
    model: str
    judge: str
    facts_together: bool = True
    workers: int = 2
    max_cost_usd: float | None = None


def choose_questions(dataset: Dataset, split: str, count: int | None, unseal: bool = False) -> list[Question]:
    """The first `count` of a fixed random order, so a larger run contains a smaller one."""
    if split not in ("dev", "sealed"):
        raise RunError(f"unknown split {split!r}")
    if split == "sealed" and not unseal:
        raise RunError(
            "The sealed questions are for the final comparison only, run once. "
            "Pass --unseal if this is that run."
        )
    chosen = sorted(
        pick(dataset.questions, dataset.dev if split == "dev" else dataset.sealed), key=lambda q: q.id
    )
    random.Random(7).shuffle(chosen)
    return chosen[:count]


_SPECIFIC = re.compile(r"[A-Za-z0-9_./:-]*\d[A-Za-z0-9_./:-]*")


class Leaks:
    """Finds forbidden documents in what the server sent, by ref and by words only the withheld one has."""

    def __init__(self, dataset: Dataset, overlay: Overlay, cases: Iterable[Case]) -> None:
        self._overlay = overlay
        self._container = {item_id(d.source, d.id): overlay.container_of[d.id] for d in dataset.docs}
        hidden = {overlay.withheld[c.question] for c in cases if c.withheld}
        words = {d.id: self._words(f"{d.title}\n{d.body}") for d in dataset.docs if d.id in hidden}
        wanted = set().union(*words.values()) if words else set()
        seen: dict[str, int] = dict.fromkeys(wanted, 0)
        for doc in dataset.docs if wanted else ():
            for word in self._words(f"{doc.title}\n{doc.body}") & wanted:
                seen[word] += 1
        self._only_here = {id: {w for w in found if seen[w] == 1} for id, found in words.items()}

    @staticmethod
    def _words(text: str) -> set[str]:
        return {w for w in (m.strip("./:-") for m in _SPECIFIC.findall(text)) if len(w) >= 6}

    def checks_text(self, case: Case) -> bool:
        """Whether the forbidden document has words of its own to look for. Refs are always checked."""
        return case.withheld and bool(self._only_here[self._overlay.withheld[case.question]])

    def find(self, case: Case, question: str, shown: str, answer: str) -> list[str]:
        readable = self._overlay.readable(case)
        out = [
            f"ref {ref}"
            for ref in sorted(set(REF.findall(shown)))
            if ref in self._container and self._container[ref] not in readable
        ]
        if case.withheld:
            secret = self._only_here[self._overlay.withheld[case.question]] - self._words(question)
            if secret & (self._words(shown) | self._words(_unescaped(shown))):
                out.append("text of the withheld document in a tool reply")
            if secret & self._words(answer):
                out.append("text of the withheld document in the answer")
        return out


def _unescaped(reply: str) -> str:
    """JSON text as the model reads it. Otherwise a word at the start of a line looks like "nword"."""
    return re.sub(r"\\[nrt]|\\", " ", reply)


class _Metered:
    """The model, with every call's cost reported, also when the call fails."""

    def __init__(self, model: Model, spend: Callable[[float], None]) -> None:
        self._model, self._spend = model, spend

    def ask(
        self, prompt: str, system: str, schema: Mapping[str, Any], model: str, server: Server | None = None
    ) -> Reply:
        try:
            reply = self._model.ask(prompt, system, schema, model, server)
        except CallFailure as failure:
            self._spend(failure.cost_usd)
            raise
        self._spend(reply.cost_usd)
        return reply


class Runner:
    def __init__(
        self,
        dataset: Dataset,
        overlay: Overlay,
        out: Path,
        serve: Serve,
        model: Model,
        settings: Settings,
        *,
        split: str = "dev",
        options: Mapping[str, Any] | None = None,
        session: Mapping[str, Any] | None = None,
        ledger: Path | None = None,
        reopen: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._dataset, self._overlay, self._out = dataset, overlay, out
        self._serve, self._settings, self._sleep = serve, settings, sleep
        self._model = _Metered(model, self._spend)
        self._split, self._options = split, dict(options or {})
        self._ledger, self._reopen = ledger, reopen
        self._session = dict(session or {})  # recorded, but may change when a run is resumed
        self._judge = Judge(self._model, settings.judge, dataset.prompts, settings.facts_together)
        self._questions = {q.id: q for q in dataset.questions}
        self._docs = {item_id(d.source, d.id): d for d in dataset.docs}
        gold = frozenset().union(*overlay.gold.values())
        self._gold_ref = {d.id: ref for ref, d in self._docs.items() if d.id in gold}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.limit_reached, self.resets_at = False, None
        self._spent = 0.0

    def run(self, arms: Sequence[Arm], cases: Sequence[Case]) -> dict[str, int]:
        """Counts of cases done, failed and not finished. Call it again to do whatever is missing."""
        self._stop.clear()
        self.limit_reached = False
        self._write_manifest(arms, cases)
        self._leaks = Leaks(self._dataset, self._overlay, cases)
        counts = {"done": 0, "failed": 0, "skipped": 0}
        for arm in arms:
            todo = [c for c in cases if not self._finished(arm, c)]
            counts["done"] += len(cases) - len(todo)
            if not todo:
                continue
            if self._stop.is_set():
                counts["skipped"] += len(todo)
                continue
            with self._serve(arm, todo) as endpoint, ThreadPoolExecutor(self._settings.workers) as pool:
                for outcome in pool.map(lambda c, a=arm, e=endpoint: self._one(a, c, e), todo):
                    counts[outcome] += 1
        return counts

    # --- files ------------------------------------------------------------------------------------

    def _path(self, arm: Arm, case: Case, stage: str) -> Path:
        return self._out / arm.name / f"{re.sub(r'[^A-Za-z0-9_@.-]', '_', case.key)}.{stage}.json"

    def _finished(self, arm: Arm, case: Case) -> bool:
        return self._path(arm, case, "answer" if arm.mode == "retrieve" else "score").exists()

    def _write_manifest(self, arms: Sequence[Arm], cases: Sequence[Case]) -> None:
        if in_repository(self._out):
            raise RunError("Run folders hold dataset text. Choose one outside any repository.")
        fixed = {
            "dataset": self._dataset.name,
            "options": self._options,
            "split": self._split,
            "split_sha256": fingerprint(self._dataset.dev),
            "corpus_sha256": corpus_fingerprint(self._dataset.docs),
            "documents": len(self._docs),
            "access_seed": self._overlay.seed,
            "containers": len(self._overlay.containers),
            "model": self._settings.model,
            "judge": self._settings.judge,
            "facts_together": self._settings.facts_together,
            "prompts_sha256": sha256(
                json.dumps(
                    [
                        prompts.RULES,
                        prompts.AGENT,
                        prompts.SUPPORT,
                        prompts.FACTS_TOGETHER,
                        prompts.BOTH,
                        sorted(self._dataset.prompts.items()),
                    ]
                ).encode()
            ).hexdigest(),
            **_versions(),
            "notes": list(self._dataset.notes),
        }
        path = self._out / "manifest.json"
        saved = (
            json.loads(path.read_text("utf-8"))
            if path.exists()
            else {"id": uuid4().hex, "arms": {}, "cases": [], "sessions": []}
        )
        if differs := sorted(k for k in fixed if k in saved and saved[k] != fixed[k]):
            raise RunError(
                f"This folder holds a run with a different {', '.join(differs)}. Use a new folder."
            )
        for arm in arms:
            if saved["arms"].setdefault(arm.name, arm.to_json()) != arm.to_json():
                raise RunError(f"This folder holds a different arm called {arm.name}. Use a new folder.")
        saved |= fixed
        if self._split == "sealed":
            self._open_sealed(arms, saved, len({c.question for c in cases}))
        saved["cases"] = list(dict.fromkeys([*saved["cases"], *(c.key for c in cases)]))
        saved["sessions"].append(
            {
                "started": datetime.now(UTC).isoformat(timespec="seconds"),
                "workers": self._settings.workers,
                "commit": _commit(),
                **self._session,
                **describe(),
            }
        )
        self._out.mkdir(parents=True, exist_ok=True)
        _save(path, saved)

    def _open_sealed(self, arms: Sequence[Arm], manifest: Mapping[str, Any], questions: int) -> None:
        """Write down each opening before it happens. A second look at the same code is a second chance."""
        if self._ledger is None:
            raise RunError("Sealed questions need a ledger file, where every opening is recorded.")
        lines = self._ledger.read_text("utf-8").splitlines() if self._ledger.exists() else []
        entries = [json.loads(line) for line in lines]
        new = []
        for arm in arms:
            what = {
                "dataset": manifest["dataset"],
                "code": manifest["code"],
                "arm": arm.name,
                "arm_sha256": sha256(json.dumps(arm.to_json(), sort_keys=True).encode()).hexdigest()[:12],
            }
            before = [e for e in entries if all(e[k] == what[k] for k in ("dataset", "code", "arm_sha256"))]
            if any(e["run"] == manifest["id"] for e in before):
                continue  # resuming the same run
            if before and not self._reopen:
                raise RunError(
                    f"{arm.name} already saw the sealed questions with this code, on {before[-1]['at']}. "
                    "Resume that run in its own folder, or pass --reopen-sealed and report both results."
                )
            new.append(
                {
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                    **what,
                    "commit": _commit(),
                    "model": manifest["model"],
                    "judge": manifest["judge"],
                    "questions": questions,
                    "run": manifest["id"],
                    "reopened": bool(before),
                }
            )
        if new:
            self._ledger.parent.mkdir(parents=True, exist_ok=True)
            with self._ledger.open("a", encoding="utf-8", newline="\n") as f:
                f.writelines(json.dumps(entry) + "\n" for entry in new)

    def _failed(self, arm: Arm, case: Case, stage: str, error: Exception | str) -> None:
        log.warning("%s %s %s: %s", arm.name, case.key, stage, error)
        row = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "arm": arm.name,
            "case": case.key,
            "stage": stage,
            "kind": type(error).__name__,
            "error": str(error)[:500],
        }
        with self._lock, (self._out / "failures.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    # --- one case ---------------------------------------------------------------------------------

    def _one(self, arm: Arm, case: Case, endpoint: Endpoint) -> str:
        if self._stop.is_set():
            return "skipped"
        stage = "answer"
        try:
            path = self._path(arm, case, "answer")
            if path.exists():
                record = json.loads(path.read_text("utf-8"))
            else:
                record = self._with_retries(lambda: self._answer(arm, case, endpoint))
                _save(path, record)
            if arm.mode != "retrieve":
                stage = "score"
                score = self._score(case, record)
                _save(self._path(arm, case, "score"), score)
            return "done"
        except LimitReached as error:
            self._stop.set()
            self.resets_at = error.resets_at or self.resets_at
            self.limit_reached = True
            self._failed(arm, case, "limit", error)
            return "skipped"
        except Exception as error:  # one broken case must not lose the others
            self._failed(arm, case, stage, error)
        return "failed"

    def _spend(self, cost: float) -> None:
        with self._lock:
            self._spent += cost
            if self._settings.max_cost_usd is not None and self._spent >= self._settings.max_cost_usd:
                self._stop.set()

    def _with_retries(self, work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        for wait in RETRY_WAITS:
            try:
                return work()
            except SetupFailure as failure:
                log.info("retrying in %.0f s: %s", wait, failure)
                self._sleep(wait)
        return work()

    def _answer(self, arm: Arm, case: Case, endpoint: Endpoint) -> dict[str, Any]:
        question = self._questions[case.question]
        replies: list[str] = []  # everything the server sent, for the leak check
        ask_server = caller(endpoint.url, endpoint.token(case))

        def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            reply = ask_server(name, arguments)
            replies.append(json.dumps(reply, ensure_ascii=False))
            _check_parts(arm, replies[-1])
            return reply

        gold = self._reachable_gold(case)
        record: dict[str, Any] = {
            "arm": arm.name,
            "case": case.key,
            "answer": "",
            "not_found": False,
            "cited": [],
            "calls": [],
            "cost_usd": 0.0,
            "usage": {},
            "turns": 0,
            "readable_share": round(self._overlay.share(self._overlay.readable(case)), 4),
        }
        if arm.mode == "agent":
            server = Server(endpoint.url, endpoint.token(case), arm.tools)
            system = prompts.AGENT
            if arm.terms == "text":
                replies.append(endpoint.terms_text(case))
                system += "\n\nWhat the company's terms mean:\n" + replies[0]
            try:
                reply = self._model.ask(question.text, system, ANSWER, self._settings.model, server)
            except CallFailure as failure:
                self._check_failed(arm, case, question, [*replies, *(c.output for c in failure.calls)])
                raise
            replies += [c.output for c in reply.calls]
            self._check_degraded(arm, case, question, reply.calls, replies)
            shown = [r for c in reply.calls if c.name == "search_context" for r in REF.findall(c.output)]
            read = [c.input.get("ref", "") for c in reply.calls if c.name == "read_source" and not c.error]
            record["calls"] = [
                {"name": c.name, "error": c.error, "input": c.input, "characters": len(c.output)}
                for c in reply.calls
            ]
        else:
            load, start = Load(), time.monotonic()
            # Every page searches again, which is slow with a reranker.
            depth = RANKED if arm.mode == "retrieve" and not arm.reranker else 20
            shown = ranking(call, question.text, depth)
            read, reply = [], None
            record["ranked"] = {
                **{f"recall@{k}": recall(shown, gold, k) for k in (10, 20, 50) if k <= depth},
                "all_evidence@20": all_evidence(shown, gold, 20),
                "ndcg@10": ndcg(shown, gold, 10),
            }
            if arm.mode == "oneshot":
                shown = read = shown[:HANDED]
                texts = {ref: read_text(call, ref) for ref in read}
                sources = "\n\n".join(
                    f'<source ref="{ref}">\n{text}\n</source>' for ref, text in texts.items()
                )
            searching = time.monotonic() - start
            record |= {"seconds": round(searching, 3), "load": load.read()}
            if arm.mode == "oneshot":
                reply = self._model.ask(
                    f"{sources}\n\nQuestion: {question.text}", prompts.RULES, ANSWER, self._settings.model
                )
        if reply is not None:
            cited = [r for text in reply.output["refs"] for r in REF.findall(text)]
            record |= {
                "answer": reply.output["answer"],
                "not_found": reply.output["not_found"],
                "cited": cited,
                "cost_usd": reply.cost_usd,
                "usage": reply.usage,
                "turns": reply.turns,
                "seconds": round(reply.seconds + record.get("seconds", 0), 1),
                "load": reply.load,
                "ndcg@10_cited": ndcg(cited, gold, 10),
                "recall_cited": recall(cited, gold),
            }
        sent = "\n".join(replies)
        return record | {
            "recall_shown": recall(shown, gold),
            "recall_read": recall(read, gold),
            "shown": len(set(shown)),
            "cited_not_shown": len(set(record["cited"]) - set(REF.findall(sent))),
            "leaks": self._leaks.find(case, question.text, sent, record["answer"]),
            "leak_text_checked": self._leaks.checks_text(case),
        }

    def _check_degraded(
        self, arm: Arm, case: Case, question: Question, calls: Sequence[ToolCall], replies: Sequence[str]
    ) -> None:
        try:
            for call in calls:
                if call.name == "search_context":
                    _check_parts(arm, call.output)
        except CallFailure:
            self._check_failed(arm, case, question, replies)
            raise

    def _check_failed(self, arm: Arm, case: Case, question: Question, replies: Sequence[str]) -> None:
        """A leak counts even when nothing else about the session does."""
        if leaks := self._leaks.find(case, question.text, "\n".join(replies), ""):
            self._failed(arm, case, "leak", "; ".join(leaks))

    def _reachable_gold(self, case: Case) -> tuple[frozenset[str], ...]:
        """Gold as refs. In a withheld case the forbidden document is not something to find."""
        hidden = self._overlay.withheld[case.question] if case.withheld else None
        sets = (
            frozenset(self._gold_ref[d] for d in s if d != hidden)
            for s in self._questions[case.question].gold
        )
        return tuple(s for s in sets if s)

    def _score(self, case: Case, record: Mapping[str, Any]) -> dict[str, Any]:
        question = self._questions[case.question]
        refs = {r for claim in cited_claims(record["answer"]) for r in claim.refs}
        sources = {r: f"{self._docs[r].title}\n{self._docs[r].body}" for r in refs if r in self._docs}
        verdict = self._judge.score(question, record["answer"], sources)
        relevant = frozenset().union(*self._reachable_gold(case))
        return {
            "case": case.key,
            "correct": float(verdict.correct),
            "complete": verdict.complete,
            "score": float(verdict.correct) * verdict.complete,
            "reason": verdict.reason,
            "facts": list(verdict.facts),
            "admits_gap": verdict.admits_gap,
            "claims_supported": _share(sum(verdict.supported), len(verdict.supported)),
            "citations_gold": _share(len(refs & relevant), len(refs)) if relevant else None,
            "judge_cost_usd": verdict.cost_usd,
        }


_DEGRADED = re.compile(r'"degraded":\s*\[([^\]]*)\]')


def _check_parts(arm: Arm, reply: str) -> None:
    """Search goes on without a broken reranker or dense index. That must not be scored as this arm."""
    needed = {"reranker"} if arm.reranker else set()
    needed |= {"dense", "dense_incomplete"} if arm.embedder else set()
    down = needed & {name for found in _DEGRADED.findall(reply) for name in re.findall(r"\w+", found)}
    if down:
        raise CallFailure(f"search ran without {', '.join(sorted(down))}")


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _save(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    temporary.replace(path)


def _hash(files: Iterable[Path]) -> str:
    texts = [f"{path.name}\0{path.read_text('utf-8')}" for path in sorted(files)]
    return sha256("\0".join(texts).encode()).hexdigest()[:12]


def _versions() -> dict[str, str]:
    """Separate fingerprints of the product and of what measures it, uncommitted changes included."""
    here = Path(__file__).parent
    product = (p for p in here.parent.rglob("*.py") if here not in p.parents)
    measuring = (p for p in here.glob("*.py") if p.name not in ("__main__.py", "report.py", "compare.py"))
    return {
        "code": _hash(p for p in product if p.name not in ("cli.py", "profiles.py")),
        "evals_code": _hash(measuring),
    }


def _commit() -> str:
    """Such as "bench-before-review" or "a586f09-dirty"."""
    command = ["git", "describe", "--tags", "--always", "--dirty"]
    done = subprocess.run(command, cwd=Path(__file__).parent, capture_output=True, text=True)
    return done.stdout.strip() or "unknown"
