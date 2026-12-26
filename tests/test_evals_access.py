from collections import Counter

import pytest
from evals_fakes import docs, question

from indexer.evals.access import FULL, Case, build_overlay, cases_for, corpus_batches, reader_batches

QUESTIONS = [question(0, ("doc1", "doc2")), question(1, ("doc7",)), question(2, (), "info_not_found", False)]


def overlay(seed=7):
    return build_overlay(docs(), QUESTIONS, seed=seed, max_share=0.05)


def test_the_same_seed_gives_the_same_access():
    a, b = overlay(), overlay()
    assert a == b
    case = Case("q0", 0.1)
    assert a.readable(case) == b.readable(case)
    assert overlay(8).readable(case) != a.readable(case)


def test_an_asker_can_read_every_gold_document():
    o = overlay()
    for q in QUESTIONS:
        for share in (0.01, 0.1, 0.5, 1.0):
            readable = o.readable(Case(q.id, share))
            assert all(o.container_of[d] in readable for s in q.gold for d in s)


def test_the_withheld_document_and_only_that_gold_document_is_forbidden():
    o = overlay()
    for q in QUESTIONS[:2]:
        for share in (0.01, 0.5, 1.0):
            readable = o.readable(Case(q.id, share, withheld=True))
            hidden = {d for s in q.gold for d in s if o.container_of[d] not in readable}
            assert hidden == {o.withheld[q.id]}


def test_a_withheld_document_missing_from_one_sufficient_set_is_not_used():
    q = question(0, ("doc1", "doc2"))
    q = type(q)(**{**vars(q), "gold": (frozenset({"doc1", "doc2"}), frozenset({"doc1", "doc3"}))})
    assert build_overlay(docs(), [q], seed=1).withheld == {"q0": "doc1"}
    q = type(q)(**{**vars(q), "gold": (frozenset({"doc2"}), frozenset({"doc3"}))})
    assert build_overlay(docs(), [q], seed=1).withheld == {}


def test_reading_shares_are_close_to_the_target_and_nested():
    o = overlay()
    shares = [0.1, 0.5, 1.0]
    sets = [o.readable(Case("q1", s)) for s in shares]
    assert sets[0] < sets[1] < sets[2] == frozenset(o.containers)
    for target, containers in zip(shares, sets, strict=True):
        assert o.share(containers) == pytest.approx(target, abs=0.06)


def test_no_container_exceeds_the_cap_and_channels_are_not_mixed():
    o = overlay()
    sizes = Counter(o.container_of.values())
    assert max(sizes.values()) <= 0.05 * 200
    by_id = {d.id: d for d in docs()}
    for container in o.containers:
        members = [by_id[d] for d, c in o.container_of.items() if c == container]
        assert len({(m.source, m.channel) for m in members}) == 1


def test_cases_cover_every_tier_and_one_withheld_variant_where_possible():
    cases = cases_for(QUESTIONS, overlay())
    assert len(cases) == 3 * 4 + 2
    assert Case("q0", 0.5, True) in cases and Case("q2", 0.5, True) not in cases
    assert len({c.key for c in cases}) == len(cases)
    assert Case.parse(cases[-1].key) == cases[-1]


def test_content_starts_readable_by_nobody_and_readers_come_separately():
    o = overlay()
    batches = list(corpus_batches(docs(), o, size=50))
    assert sum(len(b.items) for b in batches) == 200
    assert all(c.acl.mode == "restricted" and not c.acl.principals for b in batches for c in b.containers)
    known = set()
    for b in batches:
        known |= {c.id for c in b.containers}
        assert {i.container_id for i in b.items} <= known
        assert {i.source for i in b.items} <= {b.source}

    case = Case("q0", 0.1, True)
    readers = list(reader_batches(o, [case, Case("q1", 1.0)]))
    allowed = {
        c.id
        for b in readers
        for c in b.containers
        if any(p.split(":")[-1] == case.person for p in c.acl.principals)
    }
    assert allowed == o.readable(case)
    assert {c.id for b in readers for c in b.containers} == set(o.containers)
    assert all(p.email_verified for b in readers for p in b.principals)


def test_full_access_reads_everything():
    assert overlay().share(overlay().readable(Case("q2", FULL))) == 1
