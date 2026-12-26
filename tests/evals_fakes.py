"""A tiny made-up corpus in the shape of the real datasets."""

from datetime import UTC, datetime

from indexer.evals.datasets import Doc, Question

T = datetime(2026, 1, 1, tzinfo=UTC)
TOPICS = ("billing", "routing", "caching", "search")


def docs(count=200):
    out = []
    for n in range(count):
        source = ("slack", "linear", "github")[n % 3]
        topic = TOPICS[n % 4]
        out.append(
            Doc(
                f"doc{n}",
                source,
                topic if source == "slack" else None,
                f"{topic} note {n}",
                f"The {topic} limit for case {n} is LIMIT-{n:04d}.",
                T,
            )
        )
    return out


def question(n=0, gold=("doc1", "doc2"), kind="basic", answerable=True):
    facts = tuple(f"The limit is LIMIT-{g[3:]:0>4}" for g in gold)
    return Question(
        f"q{n}",
        kind,
        f"What are the limits of case {n}?",
        "; ".join(facts),
        facts,
        (frozenset(gold),) if gold else (),
        answerable,
    )
