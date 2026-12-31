"""Decide which source accounts belong to one person.

Accounts are joined only by a verified email or by an administrator, never by name. When an email may
have changed hands, nobody is joined by it and an administrator has to decide:
  - two accounts of one source have held it, at any time;
  - a deactivated account holds it. Joins made before the deactivation stay; new ones are refused.

A person id is "person:" plus the id of one of their accounts, and always means "whoever owns that
account now". So a token issued before two accounts were joined, or separated, keeps the right meaning.
"""

from __future__ import annotations

import hmac
import secrets
import sqlite3
import string
import uuid
from collections.abc import Iterable

from .models import Person

LOCAL_SOURCE = "indexer"
_PREFIX = "person:"
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)

# id, source, kind, email, email_verified, active of a principal
_Holder = tuple[str, str, str, str | None, int, int]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS email_holders(
    email TEXT, source TEXT, principal_id TEXT, PRIMARY KEY(email, principal_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS email_joins(principal_id TEXT PRIMARY KEY, email TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS email_joins_email ON email_joins(email);
CREATE TABLE IF NOT EXISTS admin_links(a TEXT, b TEXT, PRIMARY KEY(a, b)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS admin_links_b ON admin_links(b);
-- These three tables outlive the source of the account, or disconnecting and reconnecting it would join
-- accounts again that were kept apart. They hold account ids and hashes, no names or addresses.
-- Accounts an administrator took away from a person: no longer joined by email.
CREATE TABLE IF NOT EXISTS admin_separated(principal_id TEXT PRIMARY KEY) WITHOUT ROWID;
-- Keyed hashes of emails that a forgotten source had shown to be unsafe for joining. The key is in this
-- file too, so whoever has the file can test a guessed address, but nobody else can.
CREATE TABLE IF NOT EXISTS blocked_emails(hash BLOB PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS email_hash_key(key BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS person_principals(
    seq INTEGER PRIMARY KEY, principal_id TEXT NOT NULL UNIQUE, person_id TEXT NOT NULL);
-- People named after an account whose source was forgotten, and one of the accounts they have left.
CREATE TABLE IF NOT EXISTS person_aliases(
    person_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS person_principals_person ON person_principals(person_id);
"""


def create(db: sqlite3.Connection) -> None:
    for statement in _SCHEMA.split(";"):
        db.execute(statement)
    if db.execute("SELECT 1 FROM email_hash_key").fetchone() is None:
        db.execute("INSERT INTO email_hash_key VALUES (?)", (secrets.token_bytes(32),))


def person_of(db: sqlite3.Connection, principal_id: str) -> str | None:
    row = db.execute(
        "SELECT person_id FROM person_principals WHERE principal_id = ?", (principal_id,)
    ).fetchone()
    return row[0] if row else None


def principals_of(db: sqlite3.Connection, person_id: str) -> set[str]:
    """Every account of the person, active or not. Empty for an unknown person."""
    current = person_of(db, _named_after(db, person_id))
    return _column(db, "SELECT principal_id FROM person_principals WHERE person_id = ?", current)


def person_for_email(db: sqlite3.Connection, email: str) -> str | None:
    """The one person whose active account holds this verified email, or None if that is not certain."""
    normal = _normal(email)
    rows = db.execute(
        "SELECT pp.person_id, p.email, p.source"
        " FROM email_holders h JOIN principals p ON p.id = h.principal_id"
        " JOIN person_principals pp ON pp.principal_id = p.id"
        " WHERE h.email = ? AND p.active AND p.email_verified",
        (normal,),
    )
    matches = [(person_id, source) for person_id, current, source in rows if _normal(current) == normal]
    people = {person_id for person_id, _ in matches}
    if all(source == LOCAL_SOURCE for _, source in matches) and _unsafe(db, normal):
        return None     # only our own record still has it: the address may be someone else's by now
    return people.pop() if len(people) == 1 else None


def person_to_sign_in(db: sqlite3.Connection, email: str, seen_since: float) -> str | None:
    """Like person_for_email, for someone who only shows that the address is theirs today.

    A token is given to a person by hand. An address can pass to somebody else, so here an account of a
    source, listed by it since `seen_since`, must still hold it: a person added by hand, or a record the
    source has not confirmed lately, is not enough. Nor is an address that a deactivated or second account
    has held.
    """
    normal = _normal(email)
    if _unsafe(db, normal):
        return None
    person = person_for_email(db, email)
    seen = db.execute(
        "SELECT pp.person_id, p.email FROM email_holders h JOIN principals p ON p.id = h.principal_id"
        " JOIN person_principals pp ON pp.principal_id = p.id"
        " WHERE h.email = ? AND p.active AND p.email_verified AND p.source != ? AND p.observed_at >= ?",
        (normal, LOCAL_SOURCE, seen_since),
    )
    return person if any(owner == person and _normal(held) == normal for owner, held in seen) else None


def add_person(db: sqlite3.Connection, name: str, email: str) -> str:
    """The person with this email, or a new one. The administrator vouches for the email.

    A new person is an account in a source of our own, so that the same matching rules apply to it.
    """
    if not _normal(email):
        raise ValueError("an email is needed")
    if existing := person_for_email(db, email):
        return existing
    for principal_id, known in db.execute(
        "SELECT id, email FROM principals WHERE source = ?", (LOCAL_SOURCE,)
    ).fetchall():
        if _normal(known) == _normal(email):
            if _unsafe(db, _normal(email)):
                raise ValueError(
                    f"{email} was on a deactivated or shared account, so it may be someone else's now."
                    " For someone already in `indexer people list`, use their id."
                    " For someone new, sync their account first and use the id it gets."
                )
            return person_of(db, principal_id) or ""
    principal_id = f"{LOCAL_SOURCE}:user:{uuid.uuid4().hex}"
    db.execute(
        "INSERT INTO principals"
        "(id, source, kind, name, email, email_verified, is_member, active, observed_at)"
        " VALUES (?, ?, 'user', ?, ?, 1, 1, 1, 0)",
        (principal_id, LOCAL_SOURCE, name, email),
    )
    refresh(db, [principal_id])
    return person_of(db, principal_id) or ""


def link(db: sqlite3.Connection, person_id: str, principal_id: str) -> bool:
    """An administrator states that this account is this person's. True if that changed anything.

    Accounts joined to either one come along. An account taken away earlier with unlink() is joined by this
    link alone, never again by its email.
    """
    anchor = _anchor(db, person_id)
    if person_of(db, principal_id) is None:
        raise ValueError(f"not a known user account: {principal_id}")
    if anchor != principal_id:
        db.execute("INSERT OR IGNORE INTO admin_links VALUES (?, ?)", sorted((anchor, principal_id)))
    return refresh(db, [anchor, principal_id])


def unlink(db: sqlite3.Connection, person_id: str, principal_id: str) -> bool:
    """Take the account away from the person, however it was joined. A shared email won't join it again."""
    if _anchor(db, person_id) == principal_id:
        raise ValueError(f"{person_id} is named after this account; unlink the other accounts instead")
    if principal_id not in principals_of(db, person_id):
        return False
    db.execute("DELETE FROM admin_links WHERE a = ?1 OR b = ?1", (principal_id,))
    db.execute("INSERT OR IGNORE INTO admin_separated VALUES (?)", (principal_id,))
    return refresh(db, [principal_id])


def people(db: sqlite3.Connection) -> list[Person]:
    accounts: dict[str, list[tuple[str, str]]] = {}
    for person_id, principal_id, name in db.execute(
        "SELECT pp.person_id, pp.principal_id, p.name FROM person_principals pp"
        " JOIN principals p ON p.id = pp.principal_id ORDER BY pp.seq"
    ):
        accounts.setdefault(person_id, []).append((principal_id, name))
    return [
        Person(
            person_id, rows[0][1], frozenset(id for id, _ in rows if not id.startswith(LOCAL_SOURCE + ":"))
        )
        for person_id, rows in accounts.items()
    ]


def _anchor(db: sqlite3.Connection, person_id: str) -> str:
    principal_id = _named_after(db, person_id)
    if person_of(db, principal_id) is None:
        raise ValueError(f"unknown person: {person_id}")
    return principal_id


def _named_after(db: sqlite3.Connection, person_id: str) -> str:
    """The account a person id stands for. It may no longer exist."""
    principal_id = person_id.removeprefix(_PREFIX) if person_id.startswith(_PREFIX) else ""
    if person_of(db, principal_id) is None:
        row = db.execute(
            "SELECT principal_id FROM person_aliases WHERE person_id = ?", (person_id,)
        ).fetchone()
        return row[0] if row else principal_id
    return principal_id


def forget(db: sqlite3.Connection, source: str, principal_ids: set[str]) -> None:
    """Drop these accounts, all of one source. Their people keep the accounts they have elsewhere.

    What kept accounts apart stays: admin_separated, and a hash of each email that must not join.
    """
    for email in _column(db, "SELECT email FROM email_holders WHERE source = ?", source):
        if _is_blocked(email, [holder for holder in _holders(db, email) if holder[1] == source]):
            db.execute("INSERT OR IGNORE INTO blocked_emails VALUES (?)", (_hash(db, email),))
    left: set[str] = set()
    for principal_id in principal_ids:
        names = {_PREFIX + principal_id} | _column(
            db, "SELECT person_id FROM person_aliases WHERE principal_id = ?", principal_id
        )
        others = sorted(principals_of(db, _PREFIX + principal_id) - principal_ids)
        left.update(others)
        db.execute("DELETE FROM person_aliases WHERE principal_id = ?", (principal_id,))
        if others:
            db.executemany(
                "INSERT OR REPLACE INTO person_aliases VALUES (?, ?)", [(name, others[0]) for name in names]
            )
    for principal_id in principal_ids:
        db.execute("DELETE FROM admin_links WHERE a = ?1 OR b = ?1", (principal_id,))
        for table in ("email_joins", "person_principals"):
            db.execute(f"DELETE FROM {table} WHERE principal_id = ?", (principal_id,))
    db.execute("DELETE FROM email_holders WHERE source = ?", (source,))
    _regroup(db, left)


def refresh(db: sqlite3.Connection, principal_ids: Iterable[str]) -> bool:
    """Recompute people after these rows of `principals` changed. True if anyone's accounts changed."""
    touched = set(principal_ids)
    emails: set[str] = set()
    for principal_id in touched:
        row = db.execute(
            "SELECT source, kind, email, email_verified, active FROM principals WHERE id = ?", (principal_id,)
        ).fetchone()
        emails |= _column(db, "SELECT email FROM email_joins WHERE principal_id = ?", principal_id)
        if row is None:
            continue
        source, kind, email, verified, active = row
        email = _normal(email)
        if email and kind == "user" and (verified or not active):
            db.execute("INSERT OR IGNORE INTO email_holders VALUES (?, ?, ?)", (email, source, principal_id))
        # Also emails held before: a deactivation can block joins on them.
        emails |= _column(db, "SELECT email FROM email_holders WHERE principal_id = ?", principal_id)

    for email in emails:
        before = _column(db, "SELECT principal_id FROM email_joins WHERE email = ?", email)
        after = _joined_by(db, email, before)
        db.executemany("DELETE FROM email_joins WHERE principal_id = ?", [(p,) for p in before - after])
        db.executemany(
            "INSERT OR REPLACE INTO email_joins VALUES (?, ?)", [(p, email) for p in after - before]
        )
        touched |= before ^ after
    return _regroup(db, touched)


def _joined_by(db: sqlite3.Connection, email: str, already_joined: set[str]) -> set[str]:
    holders = _holders(db, email)
    if _held_twice(holders):
        return set()
    verified = {
        id for id, _, kind, current, ok, _ in holders if kind == "user" and ok and _normal(current) == email
    }
    verified -= {id for (id,) in db.execute("SELECT principal_id FROM admin_separated")}
    if _unsafe(db, email, holders):
        return verified & already_joined
    return verified


def _unsafe(db: sqlite3.Connection, email: str | None, holders: list[_Holder] | None = None) -> bool:
    """The address may have changed hands, going by what the sources show now or showed before."""
    if email is None:
        return False
    remembered = db.execute("SELECT 1 FROM blocked_emails WHERE hash = ?", (_hash(db, email),)).fetchone()
    return bool(remembered) or _is_blocked(email, _holders(db, email) if holders is None else holders)


def _holders(db: sqlite3.Connection, email: str) -> list[_Holder]:
    return db.execute(
        "SELECT p.id, p.source, p.kind, p.email, p.email_verified, p.active"
        " FROM email_holders h JOIN principals p ON p.id = h.principal_id WHERE h.email = ?",
        (email,),
    ).fetchall()


def _held_twice(holders: list[_Holder]) -> bool:
    """Two accounts of one source had the email, so it may have passed from one person to another."""
    sources = [source for _, source, *_ in holders]
    return len(set(sources)) < len(sources)


def _is_blocked(email: str, holders: list[_Holder]) -> bool:
    """No further account may join by this email."""
    # Some sources drop the email of a deactivated account, so a missing one still counts as held.
    return _held_twice(holders) or any(
        not active and _normal(current) in (email, None) for *_, current, _, active in holders
    )


def _hash(db: sqlite3.Connection, email: str) -> bytes:
    [(key,)] = db.execute("SELECT key FROM email_hash_key")
    return hmac.digest(key, email.encode("utf-8", "surrogatepass"), "sha256")


def _regroup(db: sqlite3.Connection, principal_ids: set[str]) -> bool:
    todo = set(principal_ids)
    for principal_id in principal_ids:
        todo |= _column(
            db, "SELECT principal_id FROM person_principals WHERE person_id = ?", person_of(db, principal_id)
        )
    changed = False
    while todo:
        group = _connected(db, todo.pop())
        todo -= group
        users = {
            p
            for p in group
            if db.execute("SELECT 1 FROM principals WHERE id = ? AND kind = 'user'", (p,)).fetchone()
        }
        for other in group - users:
            changed |= (
                db.execute("DELETE FROM person_principals WHERE principal_id = ?", (other,)).rowcount > 0
            )
        for user in sorted(users):
            db.execute(
                "INSERT OR IGNORE INTO person_principals(principal_id, person_id) VALUES (?, '')", (user,)
            )
        first_seen = {
            p: db.execute("SELECT seq FROM person_principals WHERE principal_id = ?", (p,)).fetchone()[0]
            for p in users
        }
        if users:
            person_id = _PREFIX + min(users, key=first_seen.__getitem__)
            for user in users:
                changed |= (
                    db.execute(
                        "UPDATE person_principals SET person_id = ?1"
                        " WHERE principal_id = ?2 AND person_id != ?1",
                        (person_id, user),
                    ).rowcount
                    > 0
                )
    return changed


def _connected(db: sqlite3.Connection, start: str) -> set[str]:
    seen, queue = {start}, [start]
    while queue:
        near = _column(
            db,
            "SELECT b FROM admin_links WHERE a = ?1 UNION SELECT a FROM admin_links WHERE b = ?1"
            " UNION SELECT other.principal_id FROM email_joins mine"
            " JOIN email_joins other ON other.email = mine.email WHERE mine.principal_id = ?1",
            queue.pop(),
        )
        queue.extend(near - seen)
        seen |= near
    return seen


def _normal(email: str | None) -> str | None:
    """Only ASCII letters are folded: Unicode folding makes different addresses, such as ß and ss, equal."""
    return (email or "").strip().translate(_ASCII_LOWER) or None


def _column(db: sqlite3.Connection, sql: str, value: str | None) -> set[str]:
    return {row[0] for row in db.execute(sql, (value,))}
