"""Is a group-writable path still private to this user?

Debian, Ubuntu, Fedora and others give each account a "user private group":
a group of the same name that holds only that account. Ubuntu then logs users
in with umask 002 (USERGROUPS_ENAB in /etc/login.defs), so their folders
(~/.local/bin, ~/.openskydive, ...) are group-writable, yet nobody else can
write to them. A check that refuses every group-writable path refuses all of
those; this tells the harmless case apart, as Debian's OpenSSH does for its
own permission checks.
"""

from __future__ import annotations

import os


def is_private_group(gid: int) -> bool:
    """True when group `gid` can hold nobody but this user: it is this user's
    primary group, no other account has it as its primary group, and it lists
    no other member. False when any of that is unknown."""
    try:
        import grp
        import pwd

        me = pwd.getpwuid(os.getuid())
        members = grp.getgrgid(gid).gr_mem
        shared = any(p.pw_gid == gid and p.pw_uid != me.pw_uid for p in pwd.getpwall())
    except (ImportError, AttributeError, KeyError, OSError):
        return False
    return me.pw_gid == gid and not shared and all(name == me.pw_name for name in members)
