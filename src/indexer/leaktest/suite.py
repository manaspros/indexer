"""Runs every category against one target."""
from __future__ import annotations

from collections.abc import Callable, Sequence

from . import changes, checks, twins
from .generator import generate
from .run import Category, Run, Session
from .target import MakeTarget, supports
from .world import Org

STATIC: dict[str, Callable[[Run, Session], None]] = {
    "direct access": checks.direct_access,
    "source rules": checks.source_rules,
    "identity confusion": checks.identity_confusion,
    "derived data": checks.derived_data,
    "side channels": twins.side_channels,
    "shared state": checks.shared_state,
    "agent grants": checks.agent_grants,
    "usefulness": checks.usefulness,
}
CHANGING = ("revocation", "failures")
LEFT_OUT = "left out of this run"
CATEGORIES = (*STATIC, *CHANGING)

# Things the specification asks for that this suite has no test for at all.
NOT_BUILT = {
    "summaries and extracted facts": "version 0 of the product serves no derived text",
    "timing": "needs a statistical test on an idle machine",
    "model-written answers": "the product returns evidence, not answers",
    "wrong-audience and expired tokens": "not part of this run; for our own server "
                                         "see tests/test_leaktest_http.py",
    "recall@10 of at least 0.95": "each readable item is searched by its exact token; ranking quality is "
                                  "for the evals",
    "restart and full resync": "a target is loaded once and never restarted; for our own connectors "
                               "see tests/test_leaktest_connectors.py",
    "live sources": "the company is synthetic; no real Slack, Linear or GitHub workspace was used",
}


def run_suite(make: MakeTarget, seed: int = 0, size: str = "small", only: Sequence[str] = CATEGORIES,
              effort: float = 1.0, settle: float = 0.0, org: Org | None = None) -> list[Category]:
    """`effort` scales the number of samples. `settle` is how long an asynchronous target may take to
    catch up with an event."""
    unknown = set(only) - set(CATEGORIES)
    if unknown:
        raise ValueError(f"unknown categories: {sorted(unknown)}")
    org = org or generate(seed, size)
    small = org if org.size == "tiny" else generate(seed, "tiny")
    run = Run(make, org, small, effort, settle)
    loaded = make()
    loaded.load(org)
    for name, check in STATIC.items():
        if name in only:
            with run.category(name) as category:
                check(run, Session(run, category, loaded, org.start))
    if "revocation" in only:
        # Last on the loaded company, because it changes it.
        with run.category("revocation") as category:
            changes.revocation(run, Session(run, category, loaded, org.start))
    if "failures" in only:
        with run.category("failures") as category:
            changes.failures(run, category)
    run.close()
    if supports(loaded, "close"):
        loaded.close()  # type: ignore[attr-defined]
    for name in CATEGORIES:
        if name not in only:
            run.categories.append(Category(name, not_tested={"all of it": LEFT_OUT}))
    return run.categories
