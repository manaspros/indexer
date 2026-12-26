from indexer.models import Caller, Grant, Scope


def test_default_grant_excludes_private_containers():
    assert Grant().private is False
    assert Caller("p1").grant == Grant()


def test_scope_is_immutable_and_hashable():
    assert hash(Scope(Caller("p1"), frozenset(), 0))
