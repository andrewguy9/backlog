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
from collections.abc import Iterable

from backlog.model import Task, Type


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


def launch_refusal(batch: Iterable[Task], t: Type, daemon_uid: int) -> str | None:
    """Why this batch must not run as `daemon_uid`, or None if it may.

    A task runs with the daemon's identity, so every task in the batch and the
    type whose script becomes the command line must be owned by that identity.
    A row with no recorded owner (uid < 0: legacy, or a database written by
    something else) belongs to nobody and never runs. The machine asks this
    before every ReserveAndSpawn; the shell never decides.
    """
    if daemon_uid < 0:
        return "daemon has no uid; refusing to run anything"
    if t.uid != daemon_uid:
        return f"type {t.name!r} is owned by uid {t.uid}, not this daemon's uid {daemon_uid}; refusing to run"
    for task in batch:
        if task.uid != daemon_uid:
            return f"task {task.id[:8]} was submitted by uid {task.uid}, not this daemon's uid {daemon_uid}; refusing to run"
    return None
