"""Turns category results into JSON and a readable report. A skipped check is never shown as passed."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

from .run import DIFFERENCE, LEAK, Category
from .suite import LEFT_OUT, NOT_BUILT

SHOWN = 5       # findings listed per category in the readable report


def verdict(categories: Sequence[Category]) -> str:
    if any(c.status == "failed" for c in categories):
        return "failed"
    tried = [c.status for c in categories if c.not_tested.get("all of it") != LEFT_OUT]
    if tried and set(tried) == {"passed"}:
        return "passed"
    return "partly tested" if {"passed", "partly tested"} & set(tried) else "not tested"


def leak_statement(category: Category) -> str:
    """What the number of leaks does and does not show."""
    leaks = sum(f.kind in (LEAK, DIFFERENCE) for f in category.findings)
    scenarios = len(category.scenarios)
    if leaks:
        return f"{leaks} leaks or differences found"
    apart = len(category.scenarios_without_access)
    others = f", and in {apart} more by callers with no access to anything" if apart else ""
    if not scenarios:
        return f"0 leaks{others}" if apart else "no leak scenarios run"
    bound = min(1.0, 3 / scenarios)
    return (f"0 leaks in {scenarios} distinct scenarios "
            f"(rate below about {bound:.2%} at 95% confidence){others}")


def as_json(categories: Sequence[Category], target: str, seed: int, size: str,
            seconds: float, cpu_seconds: float) -> dict[str, Any]:
    return {
        "target": target,
        "seed": seed,
        "size": size,
        "seconds": round(seconds, 2),
        "cpu_seconds": round(cpu_seconds, 2),
        "result": verdict(categories),
        "categories": [
            {
                "name": c.name,
                "status": c.status,
                "probes": c.probes,
                "distinct_scenarios": len(c.scenarios),
                "scenarios_without_access": len(c.scenarios_without_access),
                "leaks": leak_statement(c),
                "findings_by_kind": dict(Counter(f.kind for f in c.findings)),
                "findings": [asdict(f) for f in c.findings],
                "not_tested": c.not_tested,
                "limits": c.limits,
                "numbers": c.numbers,
                "seconds": round(c.seconds, 2),
            }
            for c in categories
        ],
        "not_tested_anywhere": NOT_BUILT,
    }


def as_text(report: dict[str, Any]) -> str:
    lines = [
        f"# Leak and revocation report: {report['target']}",
        "",
        f"Result: **{report['result']}**. Size {report['size']}, seed {report['seed']}, "
        f"{report['seconds']} seconds, of which {report['cpu_seconds']} on the processor.",
        "",
        "| Category | Result | Probes | Leaks | Seconds |",
        "|---|---|---:|---|---:|",
    ]
    for c in report["categories"]:
        lines.append(f"| {c['name']} | {c['status']} | {c['probes']} | {c['leaks']} | {c['seconds']} |")
    lines += ["", "A scenario is one person, place, route and situation. The rate assumes scenarios are "
              "independent, which is only roughly true, and holds for this synthetic company only.", ""]
    for c in report["categories"]:
        if c["findings"]:
            lines += [f"## Findings: {c['name']}", ""]
            kinds = ", ".join(f"{count} {kind}" for kind, count in sorted(c["findings_by_kind"].items()))
            lines += [f"{kinds}. First {min(SHOWN, len(c['findings']))}:", ""]
            lines += [_finding(f) for f in c["findings"][:SHOWN]] + [""]
    lines += ["## Not tested", ""]
    for c in report["categories"]:
        lines += [f"- {c['name']}, {what}: {why}" for what, why in sorted(c["not_tested"].items())]
    lines += ["", "The suite itself has no test for these:", ""]
    for c in report["categories"]:
        lines += [f"- {c['name']}, {what}: {why}" for what, why in sorted(c["limits"].items())]
    lines += [f"- {what}: {why}" for what, why in report["not_tested_anywhere"].items()]
    lines += ["", "## Measurements", ""]
    for c in report["categories"]:
        for name, value in c["numbers"].items():
            lines += _number(c["name"], name, value)
    return "\n".join(lines) + "\n"


def _finding(finding: dict[str, Any]) -> str:
    during = f" ({finding['during']})" if finding["during"] else ""
    return (f"- {finding['kind']} by {finding['route']}: {finding['identity']}, "
            f"{finding['item_id'] or 'no item'}, {finding['detail']}{during}")


def _number(category: str, name: str, value: Any) -> list[str]:
    if isinstance(value, dict):
        return [f"- {category}, {name}:", *(f"  - {key}: {item}" for key, item in value.items())]
    if isinstance(value, list):
        return [f"- {category}, {name}: {len(value)}"]
    return [f"- {category}, {name}: {value}"]
