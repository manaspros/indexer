import sqlite3

import pytest

from indexer import identity


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE principals(id TEXT PRIMARY KEY, source TEXT, kind TEXT, name TEXT, email TEXT,"
        " email_verified INTEGER, is_member INTEGER, active INTEGER)")
    identity.create(connection)
    return connection


def put(db, id, email=None, verified=True, active=True, name="Asha", kind="user"):
    db.execute("INSERT OR REPLACE INTO principals VALUES (?,?,?,?,?,?,1,?)",
               (id, id.split(":")[0], kind, name, email, verified, active))
    return identity.refresh(db, [id])


def together(db, a, b):
    return identity.person_of(db, a) == identity.person_of(db, b)


def test_verified_email_joins_accounts_across_sources(db):
    put(db, "slack:1", "asha@co.com")
    assert put(db, "github:1", " Asha@CO.com ")
    assert together(db, "slack:1", "github:1")
    person = identity.person_of(db, "slack:1")
    assert identity.principals_of(db, person) == {"slack:1", "github:1"}


def test_same_name_never_joins(db):
    put(db, "slack:1")
    put(db, "github:1")
    assert not together(db, "slack:1", "github:1")


def test_unverified_email_never_joins(db):
    put(db, "slack:1", "asha@co.com")
    put(db, "github:1", "asha@co.com", verified=False)
    assert not together(db, "slack:1", "github:1")


def test_email_that_stops_being_verified_ends_the_join(db):
    put(db, "slack:1", "asha@co.com")
    put(db, "github:1", "asha@co.com")
    put(db, "github:1", "asha@co.com", verified=False)
    assert not together(db, "slack:1", "github:1")


def test_changed_email_ends_the_join(db):
    put(db, "slack:1", "asha@co.com")
    put(db, "github:1", "asha@co.com")
    put(db, "github:1", "other@co.com")
    assert not together(db, "slack:1", "github:1")


@pytest.mark.parametrize("old_state", ["deactivated", "renamed", "active"])
def test_email_reused_in_one_source_joins_nobody(db, old_state):
    put(db, "slack:old", "asha@co.com")
    put(db, "github:1", "asha@co.com")
    if old_state == "deactivated":
        put(db, "slack:old", "asha@co.com", active=False)
    if old_state == "renamed":
        put(db, "slack:old", "asha.old@co.com")
    put(db, "slack:new", "asha@co.com")
    assert not together(db, "slack:new", "github:1")
    assert not together(db, "slack:new", "slack:old")


def test_new_account_does_not_join_an_email_with_a_deactivated_account(db):
    put(db, "slack:old", "asha@co.com", active=False)
    put(db, "github:new", "asha@co.com")
    assert not together(db, "slack:old", "github:new")


def test_deactivating_one_account_keeps_the_existing_person(db):
    put(db, "slack:1", "asha@co.com")
    put(db, "github:1", "asha@co.com")
    person = identity.person_of(db, "slack:1")
    put(db, "slack:1", "asha@co.com", active=False)
    assert identity.principals_of(db, person) == {"slack:1", "github:1"}
    put(db, "linear:1", "asha@co.com")
    assert not together(db, "linear:1", "github:1")


def test_admin_link_joins_and_unlink_separates(db):
    put(db, "slack:1")
    put(db, "github:1", "a@x.com")
    put(db, "linear:1", "a@x.com")
    assert identity.link(db, "slack:1", "github:1")
    assert together(db, "slack:1", "linear:1")
    assert not identity.link(db, "github:1", "slack:1"), "already linked"
    assert identity.unlink(db, "slack:1", "github:1")
    assert not together(db, "slack:1", "github:1")
    assert together(db, "github:1", "linear:1")


def test_admin_link_needs_known_users(db):
    put(db, "slack:1")
    put(db, "slack:g", kind="group")
    for other in ("github:nobody", "slack:g"):
        with pytest.raises(ValueError):
            identity.link(db, "slack:1", other)


def test_groups_are_not_people(db):
    put(db, "slack:g", "team@co.com", kind="group")
    put(db, "github:1", "team@co.com")
    assert identity.person_of(db, "slack:g") is None
    assert identity.principals_of(db, identity.person_of(db, "github:1")) == {"github:1"}


def test_old_person_id_keeps_working_after_accounts_join(db):
    put(db, "slack:1")
    put(db, "github:1", "asha@co.com")
    before = identity.person_of(db, "slack:1")
    put(db, "slack:1", "asha@co.com")
    assert identity.principals_of(db, before) == {"slack:1", "github:1"}


def test_unknown_person_has_no_accounts(db):
    assert identity.principals_of(db, "person:nobody") == set()
    assert identity.principals_of(db, "") == set()


def test_refresh_reports_no_change_when_repeated(db):
    put(db, "slack:1", "asha@co.com")
    put(db, "github:1", "asha@co.com")
    assert not put(db, "github:1", "asha@co.com")


def test_result_does_not_depend_on_arrival_order(db):
    put(db, "slack:new", "asha@co.com")
    put(db, "github:1", "asha@co.com")
    assert together(db, "slack:new", "github:1")
    put(db, "slack:old", "asha@co.com", active=False)
    assert not together(db, "slack:new", "github:1")


def test_find_person_for_email_only_when_certain(db):
    put(db, "slack:1", "asha@co.com")
    put(db, "github:1", "asha@co.com")
    assert identity.person_for_email(db, "ASHA@co.com") == identity.person_of(db, "slack:1")
    assert identity.person_for_email(db, "ben@co.com") is None
    put(db, "slack:2", "asha@co.com")
    assert identity.person_for_email(db, "asha@co.com") is None
