import json
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from indexer.models import Caller, Item, Link, Scope
from indexer.ontology import (
    Glossary,
    Term,
    TermError,
    core_facts,
    entity_type,
    link_fits,
    load_terms,
    plain_text,
    suggest_terms,
    term_facts,
    term_text,
    terms_json,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def item(id: str, container: str = "pub", kind: str = "issue", body: str = "") -> Item:
    return Item(id, "linear", container, kind, id, body, NOW, NOW)


class FakeStore:
    def __init__(self, *items: Item) -> None:
        self.all = {i.id: i for i in items}

    def items(self, scope: Scope, ids: Sequence[str]) -> dict[str, Item]:
        return {i: self.all[i] for i in ids if i in self.all and self.all[i].container_id in scope.containers}


def scope(*containers: str) -> Scope:
    return Scope(Caller("p"), frozenset(containers), 1)


def term(name: str = "Stripe cutover", audience=frozenset({"pub"}), **more) -> Term:
    return Term(name, "Moving billing to Stripe.", audience,
                **{"aliases": ("billing migration",), "approved_by": "dana", "approved_at": NOW, **more})


def write(tmp_path, *terms):
    path = tmp_path / "terms.json"
    path.write_text(json.dumps({"terms": list(terms)}), encoding="utf-8")
    return path


ENTRY = {"name": "PSP", "definition": "Payment provider.", "audience": ["pub"], "aliases": ["processor"],
         "approved_by": "dana", "approved_at": "2026-12-01T00:00:00+00:00"}


def test_core_types_come_from_the_recorded_kind():
    assert entity_type(item("a", kind="pull_request")) == "CodeChange"
    assert entity_type(item("a", kind="surprise")) is None


def test_core_checks_relation_ends():
    link = Link("a", "assigned_to", "p", "recorded", ("a",))
    assert link_fits(link, "WorkItem", "Person")
    assert not link_fits(link, "Person", "WorkItem")
    assert not link_fits(link, None, "Person")
    assert not link_fits(Link("a", "owned_by", "p", "recorded", ("a",)), "WorkItem", "Person")


def test_loaded_term_is_usable_by_its_audience(tmp_path):
    glossary = load_terms(write(tmp_path, ENTRY))
    [found] = glossary.lookup(scope("pub"), FakeStore(), "Processor")
    assert (found.name, found.approved_by, found.approved_at) == ("PSP", "dana", NOW)


def test_term_without_approval_is_inactive(tmp_path):
    draft = {k: v for k, v in ENTRY.items() if not k.startswith("approved")}
    glossary = load_terms(write(tmp_path, draft))
    assert glossary.visible(scope("pub"), FakeStore()) == []
    assert glossary.expand(scope("pub"), "psp") == []
    assert [t.name for t in glossary.pending] == ["PSP"]


@pytest.mark.parametrize("change", [
    {"audience": []}, {"audience": None}, {"audience": "pub"}, {"approved_at": None}, {"approved_by": " "},
    {"approved_at": "2026-12-01T00:00:00"}, {"approved_at": "soon"}, {"aliases": "processor"}, {"name": ""},
    {"audeince": ["pub"]},
])
def test_a_mistake_in_the_file_stops_loading(tmp_path, change):
    with pytest.raises(TermError):
        load_terms(write(tmp_path, {**ENTRY, **change}))


def test_same_term_twice_for_one_audience_is_an_error(tmp_path):
    with pytest.raises(TermError, match="twice"):
        load_terms(write(tmp_path, ENTRY, ENTRY))


def test_term_outside_the_audience_looks_nonexistent():
    full, empty, store = Glossary([term()]), Glossary(), FakeStore()
    for caller in (scope("other"), scope()):
        assert full.visible(caller, store) == empty.visible(caller, store)
        assert full.lookup(caller, store, "billing migration") == []
        assert full.expand(caller, "billing migration") == []
        assert plain_text(full, caller, store) == plain_text(empty, caller, store)


def test_a_term_needs_every_container_in_its_audience():
    glossary = Glossary([term(audience=frozenset({"pub", "secret"}))])
    assert glossary.expand(scope("pub"), "billing migration") == []
    assert glossary.expand(scope("pub", "secret"), "billing migration") == ["Stripe cutover"]


def test_everyone_means_everyone_with_some_access_and_an_empty_audience_means_nobody():
    everyone, nobody = Glossary([term(audience=None)]), Glossary([term(audience=frozenset())])
    assert everyone.expand(scope("x"), "stripe cutover") == ["billing migration"]
    assert everyone.expand(scope(), "stripe cutover") == []
    assert nobody.expand(scope("x"), "stripe cutover") == []


def test_hidden_linked_items_are_dropped():
    store = FakeStore(item("a"), item("b", "secret"))
    glossary = Glossary([term(linked_items=("a", "b", "gone"))])
    [seen] = glossary.visible(scope("pub"), store)
    assert seen.linked_items == ("a",)
    assert "b" not in plain_text(glossary, scope("pub"), store).split("Related items:")[1].split("\n")[0]


def test_expansion_matches_whole_words_and_does_not_repeat_the_query():
    glossary = Glossary([term("Payment Service Provider", aliases=("PSP", "C++"))])
    assert glossary.expand(scope("pub"), "Which psp?") == ["Payment Service Provider", "C++"]
    assert glossary.expand(scope("pub"), "PSPs and capsp") == []
    assert glossary.expand(scope("pub"), "c++ build") == ["Payment Service Provider", "PSP"]


def test_suggestions_are_never_active_and_keep_the_narrowest_audience():
    text = "Our Payment Service Provider (PSP) and The Big Thing (XYZ)"
    drafts = suggest_terms([item("a", "pub", body=text), item("b", "secret", body=text)])
    assert [(t.name, t.aliases, t.audience) for t in drafts] == [
        ("Payment Service Provider", ("PSP",), frozenset({"pub", "secret"}))]
    assert Glossary(drafts).visible(scope("pub", "secret"), FakeStore()) == []


def test_suggestions_round_trip_through_the_reviewed_file(tmp_path):
    drafts = suggest_terms([item("a", body="Payment Service Provider (PSP)")])
    path = tmp_path / "terms.json"
    path.write_text(terms_json(drafts), encoding="utf-8")
    assert load_terms(path).pending == tuple(drafts)


def test_plain_text_holds_every_fact_the_structured_form_holds():
    store, full = FakeStore(item("a")), term(linked_items=("a",))
    text = plain_text(Glossary([full]), scope("pub"), store)
    assert term_text(full) in text
    for value in term_facts(full).values():
        for part in value if isinstance(value, list) else [value]:
            assert part in text
    for group in core_facts().values():
        assert all(f"{name}: {meaning}" in text for name, meaning in group.items())
