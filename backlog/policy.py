"""The single-user policy, as pure functions (PLAN 8.0).

`backlogd` serves and runs work for exactly one account: the one it runs as.
Every question about identity is answered here, so there is one place to read
when the policy changes and one place to test it. Nothing in this module
touches a socket, a database or a process; the shell asks `daemon_uid()` once
and passes the answer in.
"""

from __future__ import annotations

import os
import pwd


def daemon_uid() -> int:
    """The identity backlogd runs as, and therefore runs tasks as."""
    return os.geteuid()


def username(uid: int) -> str:
    """The account name for display; the bare number if there is no account."""
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def admits(peer_uid: int, daemon_uid: int) -> bool:
    """May a connection the kernel attributes to `peer_uid` be served at all?
    Only the daemon's own user. Anyone else is hung up on before a request is read."""
    return peer_uid == daemon_uid
