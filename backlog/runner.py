"""Reserve, spawn, delegate the lease (PLAN 7.5). Imperative; integration tested."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from typing import IO

from backlog import constraints, env, paths, script
from backlog.model import Task, Type


@dataclass
class Spawned:
    child: subprocess.Popen
    log: IO[bytes]
    log_path: str
    reservation_id: str | None = None


@dataclass
class SpawnFailure:
    exit_code: int  # 126 or 127
    log_path: str


def open_log(dbpath: str, head: Task, tag: str, argv: list[str], note: str | None = None) -> tuple[IO[bytes], str]:
    path = paths.log_path(dbpath, head.id, tag)
    f = open(path, "wb")
    if argv:
        f.write((shlex.join(argv) + "\n").encode("utf-8", "surrogateescape"))
    if note:
        f.write(f"backlogd: {note}\n".encode())
    f.flush()
    return f, path


def spawn_log(dbpath: str, head: Task, argv: list[str], note: str) -> str:
    """A ``<id>.spawn.log`` for a batch that never produced a process."""
    f, path = open_log(dbpath, head, "spawn", argv, note)
    f.close()
    return path


def launch(
    t: Type, batch: list[Task], dbpath: str, socket_path: str | None = None, trace: bool = False,
    err: IO[str] | None = None, environ: dict[str, str] | None = None,
) -> Spawned | SpawnFailure:
    """Reserve, popen, delegate the lease. reserved's exceptions propagate:
    ``DaemonNotRunningError`` (fatal) and ``ReservationError`` (refused)."""
    from reserved import sdk

    err = err or sys.stderr
    head = batch[0]
    argv = script.hydrate(script.parse_script(t.script), [x.args for x in batch])
    base_env = dict(os.environ if environ is None else environ)
    if t.venv:
        base_env = env.for_venv(base_env, t.venv)
    try:
        wanted = constraints.parse(t.requirements)
    except ValueError as exc:
        return SpawnFailure(126, spawn_log(dbpath, head, argv, f"bad requirements {t.requirements!r}: {exc}"))
    if not os.path.isdir(head.cwd):
        return SpawnFailure(126, spawn_log(dbpath, head, argv, f"working directory does not exist: {head.cwd}"))

    with sdk.Reservation(f"backlog:{head.id}", *wanted, socket_path=socket_path) as lease:
        log, provisional = open_log(dbpath, head, "pending", argv)
        if trace:
            print(shlex.join(argv), file=err, flush=True)
        try:
            child = lease.popen(
                argv, env=base_env, cwd=head.cwd, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, process_group=0, preexec_fn=env.pdeathsig(),
            )
        except FileNotFoundError as exc:
            return _spawn_failed(log, provisional, 127, f"command not found: {exc.filename or argv[0]}")
        except PermissionError as exc:
            return _spawn_failed(log, provisional, 126, f"cannot execute: {exc.filename or argv[0]}")
        except OSError as exc:
            return _spawn_failed(log, provisional, 126, f"spawn failed: {exc}")
    # The `with` has closed our copy of the lease; the child holds the only one.
    final = paths.log_path(dbpath, head.id, child.pid)
    os.rename(provisional, final)
    return Spawned(child, log, final, lease.reservation_id)


def _spawn_failed(log: IO[bytes], provisional: str, code: int, note: str) -> SpawnFailure:
    log.write(f"backlogd: {note}\n".encode())
    log.close()
    final = provisional.replace(".pending.log", ".spawn.log")
    os.rename(provisional, final)
    return SpawnFailure(code, final)


def sentinel(socket_path: str | None = None):
    """One marker reservation held for the daemon's lifetime (PLAN 7.6).

    No constraints: reserved's marker reservation claims no devices, so it
    never competes with jobs and does not depend on any device being
    configured. The lease still reports a daemon restart via ``check()``.
    """
    from reserved import sdk

    return sdk.Reservation("backlogd", socket_path=socket_path)
