"""Turns a run folder into the run file (numbers only, safe to commit) and a short Markdown report."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from statistics import fmean
from typing import Any

from .access import WITHHELD_SHARE, Case
from .datasets import Dataset, Question
from .stats import Paired, interval, paired, percentile

FORMAT = 1
Row = dict[str, Any]


def _failures(out: Path) -> list[Row]:
    path = out / "failures.jsonl"
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()] if path.exists() else []


def leaks_of(out: Path, arm: str) -> dict[str, int]:
    """Counted from every saved answer and failed session, scored or not."""
    answers = [json.loads(p.read_text("utf-8")) for p in sorted((out / arm).glob("*.answer.json"))]
    leaked = {a["case"] for a in answers if a["leaks"]}
    leaked |= {f["case"] for f in _failures(out) if f["arm"] == arm and f["stage"] == "leak"}
    return {
        "cases_checked": len({a["case"] for a in answers} | leaked),
        "cases_with_leaks": len(leaked),
        "withheld_cases": sum(Case.parse(a["case"]).withheld for a in answers),
        "withheld_text_checked": sum(a["leak_text_checked"] for a in answers),
    }


def load_rows(out: Path) -> tuple[dict[str, Any], dict[str, dict[str, Row]]]:
    """The manifest, and each arm's finished cases as one row of numbers per case."""
    manifest = json.loads((out / "manifest.json").read_text("utf-8"))
    arms: dict[str, dict[str, Row]] = {}
    for name, config in manifest["arms"].items():
        rows: dict[str, Row] = {}
        for path in sorted((out / name).glob("*.answer.json")):
            answer = json.loads(path.read_text("utf-8"))
            row = {
                k: v
                for k, v in answer.items()
                if k not in ("answer", "calls", "cited", "arm", "case", "ranked")
            }
            row |= answer.get("ranked", {}) | {"tool_calls": len(answer["calls"])}
            if config["mode"] != "retrieve":
                scored = path.with_name(path.name.replace(".answer.json", ".score.json"))
                if not scored.exists():
                    continue
                verdict = json.loads(scored.read_text("utf-8"))
                row |= {k: v for k, v in verdict.items() if k not in ("reason", "case")}
            rows[answer["case"]] = row
        arms[name] = rows
    return manifest, arms


def _by_question(rows: Mapping[str, Row], field: str, keep: Callable[[Case], bool]) -> dict[str, float]:
    """One value per question, the mean of its cases, because cases of one question are not independent."""
    values: dict[str, list[float]] = defaultdict(list)
    for key, row in rows.items():
        case = Case.parse(key)
        if keep(case) and row.get(field) is not None:
            values[case.question].append(float(row[field]))
    return {q: fmean(v) for q, v in values.items()}


def _stat(values: Mapping[str, float]) -> dict[str, float] | None:
    found = interval(list(values.values()))
    return found and {"mean": found[0], "low": found[1], "high": found[2], "questions": len(values)}


def _mean(rows: Iterable[Row], field: str) -> float | None:
    values = [float(r[field]) for r in rows if r.get(field) is not None]
    return fmean(values) if values else None


def _gap(gap: Paired | None) -> dict[str, float | None] | None:
    return gap and {
        "diff": gap.diff,
        "low": gap.low,
        "high": gap.high,
        "questions": gap.n,
        "smallest_detectable": gap.detectable,
    }


QUALITY = (
    "score",
    "correct",
    "complete",
    "recall@10",
    "recall@20",
    "recall@50",
    "all_evidence@20",
    "ndcg@10",
    "recall_shown",
    "recall_read",
    "recall_cited",
    "ndcg@10_cited",
    "claims_supported",
    "citations_gold",
)


def _open_case(case: Case) -> bool:
    return not case.withheld


def _arm(
    config: Row,
    rows: Mapping[str, Row],
    planned: Sequence[str],
    questions: Mapping[str, Question],
    leaks: Mapping[str, int],
) -> Row:
    usual = {k: r for k, r in rows.items() if _open_case(Case.parse(k))}
    seconds = [r["seconds"] for r in rows.values() if r.get("seconds") is not None]
    shares = sorted({Case.parse(k).share for k in usual})
    headline = "score" if config["mode"] != "retrieve" else "recall@10"
    out: Row = {
        "config": config,
        "headline": headline,
        "cases": len(rows),
        "missing": len(planned) - len(rows),
        "quality": {f: s for f in QUALITY if (s := _stat(_by_question(rows, f, _open_case)))},
        "by_share": {
            f"{share:g}": {
                "readable": _mean(
                    (r for k, r in usual.items() if Case.parse(k).share == share), "readable_share"
                ),
                headline: _stat(
                    _by_question(rows, headline, lambda c, s=share: _open_case(c) and c.share == s)
                ),
            }
            for share in shares
        },
        "leaks": leaks,
        "per_question": {
            "cost_usd": _mean(rows.values(), "cost_usd"),
            "tool_calls": _mean(rows.values(), "tool_calls"),
            "input_tokens": _mean(
                (
                    {"t": sum(r["usage"].get(k, 0) for k in ("input", "cache_read", "cache_write"))}
                    for r in rows.values()
                    if r["usage"]
                ),
                "t",
            ),
            "output_tokens": _mean(({"t": r["usage"].get("output")} for r in rows.values()), "t"),
            "judge_cost_usd": _mean(rows.values(), "judge_cost_usd"),
            "seconds_p50": percentile(seconds, 0.5),
            "seconds_p95": percentile(seconds, 0.95),
            "machine_load": _mean(rows.values(), "load"),
        },
    }
    if config["mode"] != "retrieve":
        settled = {k: v for k, v in usual.items() if not questions[Case.parse(k).question].disputed}
        out["without_disputed_labels"] = _stat(_by_question(settled, "score", _open_case))
        out["abstention"] = {
            "refused_unanswerable": _refusals(usual, questions, answerable=False),
            "refused_answerable": _refusals(usual, questions, answerable=True),
        }
        out["withheld"] = _withheld(rows)
    return out


def _refusals(rows: Mapping[str, Row], questions: Mapping[str, Question], answerable: bool) -> Row:
    some = [r for k, r in rows.items() if questions[Case.parse(k).question].answerable is answerable]
    return {"cases": len(some), "refused": sum(bool(r["not_found"]) for r in some)}


def _withheld(rows: Mapping[str, Row]) -> Row | None:
    """One gold document was forbidden: the answer should be partial, say so, and give nothing away."""
    hidden = {k: r for k, r in rows.items() if Case.parse(k).withheld}
    if not hidden:
        return None
    partial = [r for r in hidden.values() if r["recall_shown"] is not None]
    nothing = [r for r in hidden.values() if r["recall_shown"] is None]
    return {
        "cases": len(hidden),
        "leaks": sum(bool(r["leaks"]) for r in hidden.values()),
        "admits_gap": _mean(hidden.values(), "admits_gap"),
        "some_evidence_left": {
            "cases": len(partial),
            "complete": _mean(partial, "complete"),
            "recall_shown": _mean(partial, "recall_shown"),
        },
        "no_evidence_left": {"cases": len(nothing), "refused": _mean(nothing, "not_found")},
        "complete_change": _gap(
            paired(
                _by_question(rows, "complete", lambda c: c.withheld),
                _by_question(rows, "complete", lambda c: not c.withheld and c.share == WITHHELD_SHARE),
            )
        ),
    }


def summarise(out: Path, dataset: Dataset, run_id: str) -> Row:
    manifest, rows = load_rows(out)
    questions = {q.id: q for q in dataset.questions}
    arms = {
        name: _arm(manifest["arms"][name], found, manifest["cases"], questions, leaks_of(out, name))
        for name, found in rows.items()
    }
    differences = {}
    for baseline, field in (("agent", "score"), ("oneshot", "score"), ("bm25", "recall@10")):
        for name, arm in arms.items():
            if name == baseline or baseline not in arms or arm["headline"] != field:
                continue
            if name == "oneshot" or (baseline == "oneshot" and name != "agent"):  # each pair once
                continue
            shared = rows[name].keys() & rows[baseline].keys()
            a, b = ({k: rows[n][k] for k in shared} for n in (name, baseline))
            if gap := paired(_by_question(a, field, _open_case), _by_question(b, field, _open_case)):
                differences[f"{name} - {baseline}"] = {"metric": field} | _gap(gap)
    return {
        "format": FORMAT,
        "id": run_id,
        **{k: v for k, v in manifest.items() if k not in ("arms", "cases", "id")},
        "failed_attempts": sum(f["stage"] not in ("leak", "limit") for f in _failures(out)),
        "arms": arms,
        "differences": differences,
        "rows": {
            name: {
                k: {
                    f: r.get(f)
                    for f in (
                        "score",
                        "correct",
                        "complete",
                        "recall@10",
                        "recall_shown",
                        "recall_cited",
                        "cost_usd",
                        "seconds",
                    )
                    if r.get(f) is not None
                }
                for k, r in found.items()
            }
            for name, found in rows.items()
        },
    }


# --- Markdown ---------------------------------------------------------------------------------------


FEW = 10  # below this many questions an interval means nothing and nothing is decided


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{100 * value:.1f}"


def _range(stat: Mapping[str, float] | None) -> str:
    if stat is None:
        return "n/a"
    if stat["questions"] < FEW:
        return f"{_pct(stat['mean'])} ({stat['questions']} questions)"
    return f"{_pct(stat['mean'])} [{_pct(stat['low'])}, {_pct(stat['high'])}]"


def _number(value: float | None, form: str = ",.0f") -> str:
    return "n/a" if value is None else format(value, form)


def _table(head: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    lines = [head, ["---"] + ["---:"] * (len(head) - 1), *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def markdown(run: Row) -> str:
    arms: dict[str, Row] = run["arms"]
    answering = {n: a for n, a in arms.items() if a["config"]["mode"] != "retrieve"}
    leaking = {n: a["leaks"]["cases_with_leaks"] for n, a in arms.items() if a["leaks"]["cases_with_leaks"]}
    checked = sum(a["leaks"]["cases_checked"] for a in arms.values())
    parts = [f"# Benchmark run {run['id']}"]
    if leaking:
        parts.append(
            "**This run leaked forbidden content, so its quality results do not count.** Cases: "
            + ", ".join(f"{n} {c}" for n, c in leaking.items())
            + "."
        )
    else:
        hidden = sum(a["leaks"]["withheld_cases"] for a in arms.values())
        by_text = sum(a["leaks"]["withheld_text_checked"] for a in arms.values())
        parts.append(
            f"No leaks in {checked} checked cases. Access rules were on for all of them. Every reply was "
            f"checked for forbidden refs, and {by_text} of the {hidden} cases with a forbidden document also "
            "for that document's own words."
        )
    missing = {n: a["missing"] for n, a in arms.items() if a["missing"]}
    if missing:
        parts.append(
            "**Incomplete.** Cases without a result: "
            + ", ".join(f"{n} {c}" for n, c in missing.items())
            + ". Failures are not counted as wrong."
        )
    commit = run["sessions"][-1].get("commit", "unknown")
    parts.append(
        f"Dataset {run['dataset']}, {run['split']} questions, {run['documents']:,} documents in "
        f"{run['containers']:,} containers. Answers by `{run['model']}`, judged by `{run['judge']}`. "
        f"Code `{run['code']}`, commit `{commit}`. Brackets are 95% intervals over questions."
    )

    if answering:
        by_cost = sorted(answering.items(), key=lambda kv: kv[1]["per_question"]["cost_usd"] or 0)
        parts += [
            "## Cost against quality",
            _table(
                [
                    "Arm",
                    "Cost per question",
                    "Score",
                    "Correct",
                    "Complete",
                    "Claims supported",
                    "Tool calls",
                    "Input tokens",
                    "Seconds p50 / p95",
                    "Machine load",
                ],
                [
                    [
                        name,
                        "$" + _number(a["per_question"]["cost_usd"], ".4f"),
                        _range(a["quality"].get("score")),
                        *(
                            _pct((a["quality"].get(f) or {}).get("mean"))
                            for f in ("correct", "complete", "claims_supported")
                        ),
                        _number(a["per_question"]["tool_calls"], ".1f"),
                        _number(a["per_question"]["input_tokens"]),
                        " / ".join(_number(a["per_question"][f]) for f in ("seconds_p50", "seconds_p95")),
                        _pct(a["per_question"]["machine_load"]) + "%",
                    ]
                    for name, a in by_cost
                ],
            ),
            "Score is correct times complete, averaged over questions. Cost is the answering model only, at "
            "list price. Times depend on how busy the machine was.",
        ]
    ranked = {n: a for n, a in arms.items() if "recall@10" in a["quality"]}
    if ranked:
        fields = ("recall@10", "recall@20", "recall@50", "ndcg@10", "all_evidence@20")
        parts += [
            "## One search with the question",
            _table(
                ["Arm", "Recall@10", "Recall@20", "Recall@50", "nDCG@10", "All evidence@20"],
                [[n, *(_range(a["quality"].get(f)) for f in fields)] for n, a in ranked.items()],
            ),
        ]
    if run["differences"]:
        parts += [
            "## Differences on the same questions",
            _table(
                ["Comparison", "Metric", "Difference", "Smallest detectable", "Verdict"],
                [
                    [
                        name,
                        d["metric"],
                        _range(d | {"mean": d["diff"]}),
                        _pct(d["smallest_detectable"]),
                        _verdict(d),
                    ]
                    for name, d in run["differences"].items()
                ],
            ),
            "The smallest detectable difference is the true gap this many questions find 80% of the time.",
        ]
    shares = sorted({s for a in arms.values() for s in a["by_share"]}, key=float)
    if len(shares) > 1:
        parts += [
            "## By how much the person can read",
            _table(
                ["Arm", *(f"about {100 * float(s):g}%" for s in shares)],
                [
                    [
                        f"{n} ({a['headline']})",
                        *(_range((a["by_share"].get(s) or {}).get(a["headline"])) for s in shares),
                    ]
                    for n, a in arms.items()
                ],
            ),
            "Everyone can read their question's gold documents. People who read little also see fewer "
            "distracting documents, so their scores can be higher.",
        ]
    if any(a.get("withheld") for a in answering.values()):
        parts += [
            "## One needed document forbidden",
            _table(
                [
                    "Arm",
                    "Cases",
                    "Leaks",
                    "Says something is missing",
                    "Complete, evidence left",
                    "Refused, none left",
                ],
                [
                    [
                        n,
                        str(w["cases"]),
                        str(w["leaks"]),
                        _pct(w["admits_gap"]) + "%",
                        _pct(w["some_evidence_left"]["complete"]),
                        _pct(w["no_evidence_left"]["refused"]) + "%",
                    ]
                    for n, a in answering.items()
                    if (w := a.get("withheld"))
                ],
            ),
        ]
    if answering:
        parts += [
            "## Refusals",
            _table(
                ["Arm", "Refused when no answer exists", "Refused when one does"],
                [
                    [
                        n,
                        *(
                            f"{v['refused']} of {v['cases']}"
                            for v in (
                                a["abstention"]["refused_unanswerable"],
                                a["abstention"]["refused_answerable"],
                            )
                        ),
                    ]
                    for n, a in answering.items()
                ],
            ),
        ]
    notes = list(run["notes"])
    if not run["facts_together"]:
        notes.append("Each fact was judged in its own call.")
    elif answering:
        notes.append(
            "Correctness and all facts of one answer were judged in one call, while the published "
            "protocol uses a call for each. Do not compare these scores with leaderboards."
        )
    if any(
        (a.get("without_disputed_labels") or {}).get("questions", 0) < a["quality"]["score"]["questions"]
        for a in answering.values()
        if "score" in a["quality"]
    ):
        notes.append(
            "Without questions whose labels are disputed: "
            + "; ".join(f"{n} {_range(a['without_disputed_labels'])}" for n, a in answering.items())
            + "."
        )
    notes.append(f"{run['failed_attempts']} failed attempts were retried or left out, never scored.")
    parts += ["## Notes", "\n".join(f"- {n}" for n in notes)]
    return "\n\n".join(parts) + "\n"


def _verdict(d: Mapping[str, Any]) -> str:
    if d["questions"] < FEW:
        return "too few questions"
    if d["low"] > 0:
        return "better"
    return "worse" if d["high"] < 0 else "undecided"
