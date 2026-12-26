"""python -m indexer.evals: index a corpus, run arms, write the report. See docs/benchmarks/README.md."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from .access import SHARES, Case, build_overlay, cases_for
from .arms import ARMS, Arm, variant
from .claude import ClaudeCode
from .compare import compare
from .datasets import DatasetError, data_root, load
from .judge import Judge, check_judge
from .report import markdown, summarise
from .runner import RunError, Runner, Settings, choose_questions

LEDGER = Path(__file__).parents[3] / "docs" / "benchmarks" / "sealed-openings.jsonl"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m indexer.evals", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("dataset", choices=["erb", "saga"])
    shared.add_argument("--data", help="folder with the benchmark files (or set INDEXER_BENCH_DATA)")
    shared.add_argument("--seed", type=int, default=7, help="seed for documents and access")
    shared.add_argument("--subset", choices=["S", "M", "full"], default="S", help="saga only")
    shared.add_argument("--background", type=int, default=4000, help="erb only: random documents added")
    shared.add_argument("--full-corpus", action="store_true", help="erb only: index every document")

    index = commands.add_parser("index", parents=[shared], help="build the indexes the arms need")
    run = commands.add_parser("run", parents=[shared], help="run arms; repeat to resume")
    report = commands.add_parser("report", parents=[shared], help="write the run file and report")
    for command in (index, run):
        command.add_argument(
            "--index", type=Path, required=True, help="folder for indexes, outside the repository"
        )
        command.add_argument("--arms", nargs="+", choices=list(ARMS), default=["oneshot", "agent"])
        command.add_argument(
            "--variant",
            type=variant,
            action="append",
            default=[],
            metavar="NAME=ARM,SETTING=VALUE",
            help="another arm with other search settings, such as agent+wide=agent,candidates=400",
        )
    for command in (run, report):
        command.add_argument("--out", type=Path, required=True, help="run folder, outside the repository")
    run.add_argument("--questions", type=int, default=10)
    run.add_argument("--split", choices=["dev", "sealed"], default="dev")
    run.add_argument(
        "--unseal", action="store_true", help="allow the sealed questions, for the final run only"
    )
    run.add_argument(
        "--shares",
        type=float,
        nargs="+",
        default=list(SHARES),
        help="parts of the corpus the askers can read",
    )
    run.add_argument("--no-withheld", action="store_true", help="skip the cases with one forbidden document")
    run.add_argument("--model", default="claude-sonnet-5-6")
    run.add_argument("--judge", default="claude-sonnet-5-6")
    run.add_argument(
        "--fact-calls", action="store_true", help="judge each fact in its own call, as published"
    )
    run.add_argument(
        "--reopen-sealed",
        action="store_true",
        help="allow sealed questions that this code and arm have already seen",
    )
    run.add_argument(
        "--wait", action="store_true", help="at a usage limit, wait until it resets and go on by itself"
    )
    run.add_argument("--workers", type=int, default=2)
    run.add_argument(
        "--max-cost", type=float, help="stop starting cases once this session has spent this many dollars"
    )
    versions = commands.add_parser("compare", help="two runs of the same questions on two product versions")
    versions.add_argument("before", type=Path, help="run folder")
    versions.add_argument("after", type=Path, help="run folder")
    check = commands.add_parser(
        "check-judge", parents=[shared], help="does the judge reject answers that are wrong on purpose?"
    )
    check.add_argument("--judge", default="claude-sonnet-5-6")
    check.add_argument("--questions", type=int, default=5, help="development questions, three calls each")
    report.add_argument("--id", required=True, help="name of the run, such as 2026-12-28-erb-dev")
    report.add_argument("--to", type=Path, default=Path("docs/benchmarks/results"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    if args.command == "compare":
        try:
            print(compare(args.before, args.after))
            return 0
        except DatasetError as error:
            print(error, file=sys.stderr)
            return 2
    if args.dataset == "erb":
        options = {"background": None if args.full_corpus else args.background, "seed": args.seed}
    else:
        options = {"subset": args.subset}
    try:
        dataset = load(args.dataset, data_root(args.data), options)
        if args.command == "report":
            return _report(args, summarise(args.out, dataset, args.id))
        if args.command == "check-judge":
            judge = Judge(ClaudeCode(), args.judge, dataset.prompts)
            print(json.dumps(check_judge(judge, choose_questions(dataset, "dev", args.questions)), indent=1))
            return 0
        overlay = build_overlay(dataset.docs, dataset.questions, args.seed)
        arms = [ARMS[name] for name in args.arms] + args.variant
        from .product import Index

        index = Index(args.index, dataset, overlay)
        if args.command == "index":
            for arm in arms:
                print(f"{index.home(arm)}: {'built' if index.build(arm) else 'already built'}")
            return 0
        questions = choose_questions(dataset, args.split, args.questions, args.unseal)
        cases = cases_for(questions, overlay, args.shares, not args.no_withheld)
        model = ClaudeCode()
        settings = Settings(args.model, args.judge, not args.fact_calls, args.workers, args.max_cost)
        runner = Runner(
            dataset,
            overlay,
            args.out,
            index.serve,
            model,
            settings,
            split=args.split,
            options=options,
            session={"claude_code": model.version()},
            ledger=LEDGER,
            reopen=args.reopen_sealed,
        )
        counts = run_to_the_end(runner, arms, cases, args.wait)
    except (DatasetError, RunError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(counts))
    if runner.limit_reached:
        when = f" It resets at {_clock(runner.resets_at)}." if runner.resets_at else ""
        print(f"Paused at the usage limit.{when} Run the same command to go on.", file=sys.stderr)
        return 3
    return 0 if not counts["failed"] and not counts["skipped"] else 1


def run_to_the_end(
    runner: Runner,
    arms: Sequence[Arm],
    cases: Sequence[Case],
    wait: bool,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
) -> dict[str, int]:
    counts = runner.run(arms, cases)
    while wait and runner.limit_reached:
        seconds = max(60.0, (runner.resets_at or 0) - now() + 60) if runner.resets_at else 1800.0
        logging.info("usage limit reached, waiting %.0f minutes", seconds / 60)
        sleep(seconds)
        counts = runner.run(arms, cases)
    return counts


def _clock(at: float) -> str:
    return datetime.fromtimestamp(at).strftime("%H:%M on %d %B")


def _report(args: argparse.Namespace, run: dict) -> int:
    args.to.mkdir(parents=True, exist_ok=True)
    (args.to / f"{args.id}.json").write_text(json.dumps(run, indent=1) + "\n", "utf-8")
    (args.to / f"{args.id}.md").write_text(markdown(run), "utf-8")
    print(args.to / f"{args.id}.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
