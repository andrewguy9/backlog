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
    """The one identity in single-user mode: the uid this process runs as.

    In backlogd it is who tasks run as and who may connect. In the CLI it is
    who the daemon at the socket must turn out to be. Nothing else in the
    code base asks the operating system who it is.
    """
    return os.geteuid()


def username(uid: int) -> str:
    """The account name for display; the bare number if there is no account."""
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def startup_refusal(daemon_uid: int) -> str | None:
    """Why backlogd must not start as `daemon_uid`, or None if it may.

    Every task runs with the daemon's identity, and in single-user mode the
    daemon's own account is the only one that can submit. As root that would
    mean one account's queue runs arbitrary scripts as root, with every file
    and socket check above reduced to a formality because root passes them
    all. Nothing in this design needs root, so refuse it rather than document
    it away. The no-uid sentinel is refused for the same reason launch is.
    """
    if daemon_uid < 0:
        return "daemon has no uid; refusing to start"
    if daemon_uid == 0:
        return "backlogd must not run as root: every task would run as root; start it as the account whose work it runs"
    return None


def admits(peer_uid: int, daemon_uid: int) -> bool:
    """May a connection the kernel attributes to `peer_uid` be served at all?
    Only the daemon's own user. Anyone else is hung up on before a request is read."""
    return peer_uid == daemon_uid


def server_refusal(server_uid: int, client_uid: int) -> str | None:
    """Why the CLI must not send a request to a daemon the kernel attributes
    to `server_uid`, or None if it may. The mirror of `admits`: the daemon
    hangs up on any other uid, and the CLI likewise refuses any other uid,
    so a socket path pointed at a stranger's listener gets neither the
    request nor a chance to answer it."""
    if not admits(server_uid, client_uid):
        return f"backlogd is uid {server_uid}, expected uid {client_uid}"
    return None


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
