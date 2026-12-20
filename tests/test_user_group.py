"""A group-writable path is private only when its group can hold nobody but this user."""

import sys
from types import SimpleNamespace

import pytest

from openskydive import user_group

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX groups only")

ME = SimpleNamespace(pw_name="ana", pw_uid=1000, pw_gid=1000)
ACCOUNTS = [
    SimpleNamespace(pw_name="root", pw_uid=0, pw_gid=0),
    ME,
    SimpleNamespace(pw_name="bo", pw_uid=1001, pw_gid=1001),
    SimpleNamespace(pw_name="cy", pw_uid=1002, pw_gid=100),
]
GROUPS = {
    0: SimpleNamespace(gr_name="root", gr_mem=[]),
    100: SimpleNamespace(gr_name="users", gr_mem=[]),
    1000: SimpleNamespace(gr_name="ana", gr_mem=[]),
    1001: SimpleNamespace(gr_name="bo", gr_mem=[]),
}


@pytest.fixture
def accounts(monkeypatch):
    """A fake account database, with ana (uid 1000) as the current user. Each
    test gets its own copy of the groups, so it may change their members."""
    import grp
    import pwd

    groups = {gid: SimpleNamespace(gr_name=g.gr_name, gr_mem=list(g.gr_mem)) for gid, g in GROUPS.items()}
    monkeypatch.setattr(user_group.os, "getuid", lambda: ME.pw_uid)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: next(p for p in ACCOUNTS if p.pw_uid == uid))
    monkeypatch.setattr(pwd, "getpwall", lambda: list(ACCOUNTS))
    monkeypatch.setattr(grp, "getgrgid", lambda gid: groups[gid])
    return groups


def test_the_users_own_group_is_private(accounts):
    assert user_group.is_private_group(1000)
    accounts[1000].gr_mem = ["ana"]  # listing the user as a member changes nothing
    assert user_group.is_private_group(1000)


@pytest.mark.parametrize(
    "gid, why",
    [
        (1001, "another user's private group"),
        (0, "root's group, not this user's primary group"),
        (100, "a shared group that is another account's primary group"),
        (4242, "a group with no entry"),
    ],
)
def test_other_groups_are_not_private(accounts, gid, why):
    assert not user_group.is_private_group(gid), why


def test_a_member_besides_the_user_makes_it_shared(accounts):
    accounts[1000].gr_mem = ["ana", "bo"]
    assert not user_group.is_private_group(1000)


def test_another_account_with_the_same_primary_group_makes_it_shared(accounts, monkeypatch):
    import pwd

    twin = SimpleNamespace(pw_name="dee", pw_uid=1003, pw_gid=1000)
    monkeypatch.setattr(pwd, "getpwall", lambda: [*ACCOUNTS, twin])
    assert not user_group.is_private_group(1000)


def test_unknown_current_user_is_not_private(accounts, monkeypatch):
    import pwd

    def missing(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", missing)
    assert not user_group.is_private_group(1000)
