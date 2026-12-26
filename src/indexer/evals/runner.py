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

from . import prompts
from .access import Case, Overlay
from .arms import Arm
from .claude import LimitReached, Model, Server, SetupFailure
from .datasets import Dataset, Question, fingerprint, item_id, pick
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

    def find(self, case: Case, question: str, shown: str, answer: str) -> list[str]:
        readable = self._overlay.readable(case)
        out = [
            f"ref {ref}"
            for ref in sorted(set(REF.findall(shown)))
            if ref in self._container and self._container[ref] not in readable
        ]
        if case.withheld:
            secret = self._only_here[self._overlay.withheld[case.question]] - self._words(question)
            if secret & self._words(shown):
                out.append("text of the withheld document in a tool reply")
            if secret & self._words(answer):
                out.append("text of the withheld document in the answer")
        return out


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
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._dataset, self._overlay, self._out = dataset, overlay, out
        self._serve, self._model, self._settings, self._sleep = serve, model, settings, sleep
        self._split, self._options = split, dict(options or {})
        self._judge = Judge(model, settings.judge, dataset.prompts, settings.facts_together)
        self._questions = {q.id: q for q in dataset.questions}
        self._docs = {item_id(d.source, d.id): d for d in dataset.docs}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._spent = 0.0

    def run(self, arms: Sequence[Arm], cases: Sequence[Case]) -> dict[str, int]:
        """Counts of cases done, failed and not started. Call it again to retry whatever is missing."""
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
        if any((folder / ".git").exists() for folder in (self._out.resolve(), *self._out.resolve().parents)):
            raise RunError("Run folders hold dataset text. Choose one outside any repository.")
        fixed = {
            "dataset": self._dataset.name,
            "options": self._options,
            "split": self._split,
            "split_sha256": fingerprint(self._dataset.dev),
            "corpus_sha256": fingerprint(self._docs),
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
                        sorted(self._dataset.prompts.items()),
                    ]
                ).encode()
            ).hexdigest(),
            "code": _code_version(),
            "notes": list(self._dataset.notes),
        }
        path = self._out / "manifest.json"
        saved = (
            json.loads(path.read_text("utf-8"))
            if path.exists()
            else {"arms": {}, "cases": [], "sessions": []}
        )
        if differs := sorted(k for k in fixed if k in saved and saved[k] != fixed[k]):
            raise RunError(
                f"This folder holds a run with a different {', '.join(differs)}. Use a new folder."
            )
        for arm in arms:
            if saved["arms"].setdefault(arm.name, arm.to_json()) != arm.to_json():
                raise RunError(f"This folder holds a different arm called {arm.name}. Use a new folder.")
        saved |= fixed
        saved["cases"] = list(dict.fromkeys([*saved["cases"], *(c.key for c in cases)]))
        saved["sessions"].append(
            {
                "started": datetime.now(UTC).isoformat(timespec="seconds"),
                "workers": self._settings.workers,
                **describe(),
            }
        )
        self._out.mkdir(parents=True, exist_ok=True)
        _save(path, saved)

    def _failed(self, arm: Arm, case: Case, stage: str, error: Exception) -> None:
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
                self._spend(record["cost_usd"])
                _save(path, record)
            if arm.mode != "retrieve":
                stage = "score"
                score = self._score(case, record)
                self._spend(score["judge_cost_usd"])
                _save(self._path(arm, case, "score"), score)
            return "done"
        except LimitReached as error:
            self._stop.set()
            self._failed(arm, case, stage, error)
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
        call = caller(endpoint.url, endpoint.token(case))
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
                system += "\n\nWhat the company's terms mean:\n" + endpoint.terms_text(case)
            reply = self._model.ask(question.text, system, ANSWER, self._settings.model, server)
            shown = [r for c in reply.calls if c.name == "search_context" for r in REF.findall(c.output)]
            read = [c.input.get("ref", "") for c in reply.calls if c.name == "read_source" and not c.error]
            sent = "\n".join(c.output for c in reply.calls)
            record["calls"] = [
                {"name": c.name, "error": c.error, "input": c.input, "characters": len(c.output)}
                for c in reply.calls
            ]
        else:
            load, start = Load(), time.monotonic()
            shown = ranking(call, question.text, RANKED if arm.mode == "retrieve" else 20)
            record |= {"seconds": round(time.monotonic() - start, 3), "load": load.read()}
            read, sent, reply = [], "\n".join(shown), None
            record["ranked"] = {
                **{f"recall@{k}": recall(shown, gold, k) for k in (10, 20, 50) if k <= RANKED},
                "all_evidence@20": all_evidence(shown, gold, 20),
                "ndcg@10": ndcg(shown, gold, 10),
            }
            if arm.mode == "oneshot":
                read = shown[:HANDED]
                texts = {ref: read_text(call, ref) for ref in read}
                sent += "\n".join(texts.values())
                sources = "\n\n".join(
                    f'<source ref="{ref}">\n{text}\n</source>' for ref, text in texts.items()
                )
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
                "seconds": reply.seconds,
                "load": reply.load,
                "ndcg@10_cited": ndcg(cited, gold, 10),
                "recall_cited": recall(cited, gold),
            }
        seen = {*shown, *read}
        return record | {
            "recall_shown": recall(shown, gold),
            "recall_read": recall(read, gold),
            "shown": len(set(shown)),
            "cited_not_shown": len(set(record["cited"]) - seen - set(REF.findall(sent))),
            "leaks": self._leaks.find(case, question.text, sent, record["answer"]),
        }

    def _reachable_gold(self, case: Case) -> tuple[frozenset[str], ...]:
        """Gold as refs. In a withheld case the forbidden document is not something to find."""
        hidden = self._overlay.withheld[case.question] if case.withheld else None
        source = {d.id: ref for ref, d in self._docs.items()}
        sets = (frozenset(source[d] for d in s if d != hidden) for s in self._questions[case.question].gold)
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


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _save(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    temporary.replace(path)


def _code_version() -> str:
    """The commit, marked when the product's own code has uncommitted changes."""

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=Path(__file__).parent, capture_output=True, text=True)
        return done.stdout.strip()

    commit = git("rev-parse", "HEAD") or "unknown"
    changed = git("diff", "HEAD", "--", str(Path(__file__).parents[1]))
    return f"{commit}+{sha256(changed.encode()).hexdigest()[:8]}" if changed else commit
