"""python -m indexer.leaktest --size small --target product"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from pathlib import Path

from .generator import SIZES
from .reference import BUGS, ReferenceTarget
from .report import as_json, as_text
from .suite import CATEGORIES, run_suite
from .target import MakeTarget

OURS = {"product": "indexer.leaktest.product:direct", "product-mcp": "indexer.leaktest.product:over_mcp",
        "product-http": "indexer.leaktest.product:over_http"}


def find_target(name: str) -> MakeTarget:
    """product (store and search), product-mcp (through the MCP server), product-http (the same over HTTP),
    reference, reference:bug,bug or package.module:factory, where factory() returns a new Target."""
    module, _, rest = OURS.get(name, name).partition(":")
    if module == "reference":
        bugs = [b for b in rest.split(",") if b]
        ReferenceTarget(*bugs)      # refuse an unknown bug before the run starts
        return lambda: ReferenceTarget(*bugs)
    if not rest:
        raise ValueError("expected product, product-mcp, product-http, reference or package.module:factory")
    return getattr(importlib.import_module(module), rest)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m indexer.leaktest", description=__doc__)
    parser.add_argument("--target", default="product", help=find_target.__doc__)
    parser.add_argument("--size", choices=list(SIZES), default="small")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--only", action="append", choices=CATEGORIES, help="run this category; repeatable")
    parser.add_argument("--effort", type=float, default=1.0, help="multiplies the number of samples")
    parser.add_argument("--settle", type=float, default=0.0,
                        help="seconds an asynchronous target may take to apply an event")
    parser.add_argument("--out", type=Path, help="folder for report.md and report.json")
    parser.add_argument("--list-bugs", action="store_true", help="list the reference target's planted bugs")
    options = parser.parse_args(arguments)
    if options.list_bugs:
        print("\n".join(f"{name}: {what}" for name, what in BUGS.items()))
        return 0
    try:
        make = find_target(options.target)
        name = make().name
    except (ValueError, ImportError, AttributeError) as problem:
        print(f"cannot use target {options.target!r}: {problem}", file=sys.stderr)
        return 2
    started, cpu = time.perf_counter(), time.process_time()
    categories = run_suite(make, options.seed, options.size, options.only or CATEGORIES, options.effort,
                           options.settle)
    report = as_json(categories, name, options.seed, options.size,
                     time.perf_counter() - started, time.process_time() - cpu)
    text = as_text(report)
    if options.out:
        options.out.mkdir(parents=True, exist_ok=True)
        (options.out / "report.md").write_text(text, encoding="utf-8")
        (options.out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")    # type: ignore[union-attr]
    print(text)
    return {"passed": 0, "failed": 1, "partly tested": 3, "not tested": 3}[report["result"]]


if __name__ == "__main__":
    raise SystemExit(main())
