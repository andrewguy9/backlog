"""Launch one batch under a reservation (PLAN 7.4, 7.5)."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import IO, Any, Protocol

from backlog import constraints, env, paths, script
from backlog.model import Task, Type


class Lease(Protocol):
    def popen(self, args: list[str], *, env: dict[str, str], **kwargs: Any) -> subprocess.Popen: ...


class Sentinel(Protocol):
    def check(self) -> None: ...


class Backend(Protocol):
    """The reserved SDK, or a fake for tests."""

    def reserve(self, label: str, requirements: str) -> AbstractContextManager[Lease]: ...
    def sentinel(self) -> AbstractContextManager[Sentinel]: ...

    # Exception classes the daemon distinguishes.
    Refused: type[Exception]
    Gone: type[Exception]
    Expired: type[Exception]


@dataclass
class Running:
    tasks: list[Task]
    child: subprocess.Popen
    log: IO[bytes]
    log_path: str
    cancel_sent_at: float | None = None


@dataclass
class SpawnFailure:
    tasks: list[Task]
    exit_code: int  # 126 or 127
    log_path: str | None


class Refused(Exception):
    """No hardware fits right now; try again later."""


class Gone(Exception):
    """reserved is not running or restarted; fatal."""


def open_log(dbpath: str, head: Task, tag: str, argv: list[str], note: str | None = None) -> tuple[IO[bytes], str]:
    path = paths.log_path(dbpath, head.id, tag)
    f = open(path, "wb")
    f.write((shlex.join(argv) + "\n").encode("utf-8", "surrogateescape"))
    if note:
        f.write(f"backlogd: {note}\n".encode())
    f.flush()
    return f, path


def launch(
    t: Type, batch: list[Task], backend: Backend, dbpath: str, trace: bool = False,
    err: IO[str] | None = None, environ: dict[str, str] | None = None,
) -> Running | SpawnFailure:
    """Reserve, popen, delegate the lease. Raises Refused or Gone."""
    err = err or sys.stderr
    head = batch[0]
    parsed = script.parse_script(t.script)
    argv = script.hydrate(parsed, [x.args for x in batch])
    base_env = dict(os.environ if environ is None else environ)
    if t.venv:
        base_env = env.for_venv(base_env, t.venv)
    try:
        constraints.parse(t.requirements)
    except ValueError as exc:
        log, path = open_log(dbpath, head, "spawn", argv, f"bad requirements {t.requirements!r}: {exc}")
        log.close()
        return SpawnFailure(batch, 126, path)
    if not os.path.isdir(head.cwd):
        log, path = open_log(dbpath, head, "spawn", argv, f"working directory does not exist: {head.cwd}")
        log.close()
        return SpawnFailure(batch, 126, path)

    try:
        with backend.reserve(f"backlog:{head.id}", t.requirements) as lease:
            log, provisional = open_log(dbpath, head, "pending", argv)
            if trace:
                print(shlex.join(argv), file=err, flush=True)
            try:
                child = lease.popen(
                    argv, env=base_env, cwd=head.cwd, stdin=subprocess.DEVNULL, stdout=log,
                    stderr=subprocess.STDOUT, process_group=0, preexec_fn=env.pdeathsig(),
                )
            except FileNotFoundError as exc:
                return _spawn_failed(log, provisional, batch, 127, f"command not found: {exc.filename or argv[0]}")
            except PermissionError as exc:
                return _spawn_failed(log, provisional, batch, 126, f"cannot execute: {exc.filename or argv[0]}")
            except OSError as exc:
                return _spawn_failed(log, provisional, batch, 126, f"spawn failed: {exc}")
    except backend.Gone as exc:
        raise Gone(str(exc)) from exc
    except backend.Refused as exc:
        raise Refused(str(exc)) from exc
    # The `with` has closed our copy of the lease; the child holds the only one.
    final = paths.log_path(dbpath, head.id, child.pid)
    os.rename(provisional, final)
    return Running(batch, child, log, final)


def _spawn_failed(log: IO[bytes], provisional: str, batch: list[Task], code: int, note: str) -> SpawnFailure:
    log.write(f"backlogd: {note}\n".encode())
    log.close()
    final = provisional.replace(".pending.log", ".spawn.log")
    os.rename(provisional, final)
    return SpawnFailure(batch, code, final)


class ReservedBackend:
    """The real thing."""

    def __init__(self, socket_path: str | None = None) -> None:
        from reserved import sdk

        self._sdk = sdk
        self._socket = socket_path
        self.Refused = sdk.ReservationError
        self.Gone = sdk.DaemonNotRunningError
        self.Expired = sdk.ReservationExpiredError

    def reserve(self, label: str, requirements: str):
        return self._sdk.Reservation(label, *constraints.parse(requirements), socket_path=self._socket)

    def sentinel(self):
        return self._sdk.Reservation("backlogd", self._sdk.DeviceConstraint("cpu"), socket_path=self._socket)
