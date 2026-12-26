"""The same questions against two versions of the product, compared case by case."""

from __future__ import annotations

from pathlib import Path

from .access import Case
from .datasets import DatasetError
from .report import _by_question, _gap, _number, _pct, _range, _table, _verdict, leaks_of, load_rows
from .stats import paired

# Everything but the product must be equal, or a difference would have more than one possible cause.
SAME = (
    "dataset",
    "split_sha256",
    "corpus_sha256",
    "access_seed",
    "model",
    "judge",
    "facts_together",
    "prompts_sha256",
    "evals_code",
)
QUALITY = ("score", "correct", "complete", "claims_supported", "recall_shown", "recall@10", "ndcg@10")
EFFORT = {"cost_usd": ".4f", "tool_calls": ".1f", "input_tokens": ",.0f", "seconds": ".1f"}


def compare(before: Path, after: Path) -> str:
    """Markdown with after minus before, over the cases both runs finished."""
    (old, old_rows), (new, new_rows) = load_rows(before), load_rows(after)
    if differs := [k for k in SAME if old.get(k) != new.get(k)]:
        raise DatasetError(f"These runs also differ in {', '.join(differs)}, so they cannot be compared.")
    arms = [a for a in old["arms"] if a in new["arms"] and old["arms"][a] == new["arms"][a]]
    if not arms:
        raise DatasetError("These runs have no arm in common.")
    parts = [
        "# Two versions, same questions",
        "\n".join(
            f"- {word}: commit `{m['sessions'][-1]['commit']}`, code `{m['code']}`"
            for word, m in (("Before", old), ("After", new))
        ),
    ]
    if old["code"] == new["code"]:
        parts.append("**Both runs used the same product code**, so any difference is chance.")
    tools = [m["sessions"][-1].get("claude_code") for m in (old, new)]
    if tools[0] != tools[1]:
        parts.append(f"Claude Code changed too, from {tools[0]} to {tools[1]}.")
    for arm in arms:
        parts += _arm(arm, before, after, old_rows[arm], new_rows[arm])
    parts.append(
        "Differences are after minus before, in points for quality, with 95% intervals over questions. "
        "Cases with a forbidden document count only for leaks. Seconds depend on how busy the machine was."
    )
    return "\n\n".join(parts) + "\n"


def _arm(name: str, before: Path, after: Path, old: dict, new: dict) -> list[str]:
    shared = old.keys() & new.keys()
    a, b = ({k: _with_tokens(rows[k]) for k in shared} for rows in (old, new))
    lines = []
    for field in (*QUALITY, *EFFORT):
        was, now = (_by_question(rows, field, _open) for rows in (a, b))
        gap = _gap(paired(now, was))
        if gap is None:
            continue
        both = was.keys() & now.keys()
        means = [sum(values[q] for q in both) / len(both) for values in (was, now)]
        if field in QUALITY:
            change, shown = _range(gap | {"mean": gap["diff"]}), [_pct(m) for m in means]
            detectable = _pct(gap["smallest_detectable"])
        else:
            form = EFFORT[field]
            change = f"{gap['diff']:{form}} [{gap['low']:{form}}, {gap['high']:{form}}]"
            shown = [_number(m, form) for m in means]
            detectable = _number(gap["smallest_detectable"], form)
        verdict = _verdict(gap)
        if field in EFFORT:
            verdict = {"better": "higher", "worse": "lower"}.get(verdict, verdict)
        lines.append([field, *shown, change, detectable, verdict])
    leaks = [leaks_of(folder, name)["cases_with_leaks"] for folder in (before, after)]
    left_out = len(old.keys() ^ new.keys())
    questions = len({Case.parse(k).question for k in shared if _open(Case.parse(k))})
    return [
        f"## {name}",
        f"{questions} questions in both runs. Cases with leaks: {leaks[0]} before, {leaks[1]} after. "
        f"Finished in only one run and left out: {left_out}.",
        _table(["Measure", "Before", "After", "Change", "Smallest detectable", "Verdict"], lines),
    ]


def _open(case: Case) -> bool:
    return not case.withheld


def _with_tokens(row: dict) -> dict:
    used = [row["usage"].get(k, 0) for k in ("input", "cache_read", "cache_write")] if row["usage"] else []
    return row | {"input_tokens": sum(used) if used else None}
