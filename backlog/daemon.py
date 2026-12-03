"""backlogd: the imperative shell around ``machine.update`` (PLAN section 7).

The shell owns every OS resource: the database connection, child processes
and their log files, signal handlers, the timer, and the sentinel
reservation. It translates each of those into events, reads a ``View`` of the
database, calls ``update``, and performs the commands that come back. Any
command whose result matters becomes another event. Decisions live in
``machine.py``; nothing here decides anything.
"""

from __future__ import annotations

import fcntl
import os
import select
import signal
import sys
import time
from collections import deque
from collections.abc import Callable
from typing import IO

from docopt import DocoptExit, docopt

from backlog import __version__, db, paths, policy, runner, server, store
from backlog.machine import (
    Machine, View, Event, Command, Tick, ChildExited, Launched, Refused, SpawnFailed, ReservedGone,
    SentinelExpired, Claimed, ClaimFailed, PendingFailed, StopRequested, ReserveAndSpawn, Signal, Claim,
    Finish, FailPending, Log, Exit, update, mates_limit,
)

USAGE = """backlogd

Usage:
    backlogd [-t] [--db=<path>] [--listen=<path>] [--poll=<seconds>] [--socket=<path>] [--kill-grace=<seconds>]
    backlogd (-h | --help)
    backlogd --version

Options:
    -t                  Echo each command line to stderr as it starts.
    --db=<path>         SQLite database. Defaults to BACKLOG_DB or the data dir.
    --listen=<path>     Socket the `backlog` CLI connects to. Defaults to
                        BACKLOG_SOCKET or the private data dir (see INSTALL.md).
    --poll=<seconds>    Seconds between scheduler passes [default: 1].
    --socket=<path>     reserved socket; passed through to the SDK.
    --kill-grace=<seconds>
                        Seconds between SIGTERM and SIGKILL on cancel or
                        shutdown [default: 10].
"""

KILL_GRACE = 10.0


class _Exit(Exception):
    def __init__(self, code: int) -> None:
        self.code = code


class Shell:
    def __init__(
        self, conn, dbpath: str, *, uid: int, listen: str | None = None, socket_path: str | None = None,
        trace: bool = False, poll: float = 1.0, kill_grace: float = KILL_GRACE, err: IO[str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`uid` is who this daemon is, and so whose rows it schedules and whose
        identity its tasks run with. main() asks policy.daemon_uid() once and
        passes it in; nothing below asks again."""
        self.conn = conn
        self.dbpath = dbpath
        self.uid = uid
        self.listen = listen
        self.listener: server.Listener | None = None
        self.socket_path = socket_path
        self.trace = trace
        self.poll = poll
        self.clock = clock
        self.err = err or sys.stderr
        self.state = Machine(kill_grace=kill_grace, env=dict(os.environ), uid=uid)
        self.children: dict[int, runner.Spawned] = {}
        self.stop_flag = False
        self.stop_sent = False

    def log(self, msg: str) -> None:
        print(f"backlogd: {msg}", file=self.err, flush=True)

    # ------------------------------------------------------------ startup

    def sweep(self) -> None:
        orphans = db.sweep_orphans(self.conn, uid=self.state.uid)
        for t in orphans:
            if t.log:
                try:
                    with open(t.log, "ab") as f:
                        f.write(b"backlogd: orphaned by daemon restart\n")
                except OSError:
                    pass
        if orphans:
            self.log(f"marked {len(orphans)} orphaned task(s) failed")

    def request_stop(self, *_: object) -> None:
        self.stop_flag = True

    # ------------------------------------------------------------- view

    def view(self) -> View:
        head = db.head(self.conn, uid=self.state.uid)
        head_type = db.head_type(self.conn, head, uid=self.state.uid) if head else None
        limit = mates_limit(head, head_type)
        mates = tuple(db.batch_mates(self.conn, head, None if limit < 0 else limit, uid=self.state.uid)) if limit else ()
        rowids = [t.rowid for r in self.state.running.values() for t in r.tasks]
        rows = {t.rowid: t for t in db.tasks_by_rowid(self.conn, rowids, uid=self.state.uid)} if rowids else {}
        return View(head, head_type, mates, frozenset(db.cancel_requested_rowids(self.conn, uid=self.state.uid)), rows)

    # ---------------------------------------------------------- commands

    def perform(self, cmd: Command) -> list[Event]:
        from reserved import sdk

        match cmd:
            case ReserveAndSpawn(t, batch):
                try:
                    res = runner.launch(t, list(batch), self.dbpath, self.socket_path, trace=self.trace, err=self.err)
                except sdk.DaemonNotRunningError as exc:
                    return [ReservedGone(str(exc))]
                except sdk.ReservationError:
                    return [Refused(batch)]
                if isinstance(res, runner.SpawnFailure):
                    return [SpawnFailed(batch, res.exit_code, res.log_path)]
                self.children[res.child.pid] = res
                return [Launched(batch, res.child.pid, res.log_path)]
            case Signal(pid, sig):
                _killpg(pid, sig)
                return []
            case Claim(batch, pid, log_path):
                ok = db.try_claim(self.conn, list(batch), pid, log_path, uid=self.state.uid)
                return [Claimed(pid) if ok else ClaimFailed(pid)]
            case Finish(outcomes):
                db.finish(self.conn, list(outcomes), uid=self.state.uid)
                return []
            case FailPending(batch, exit_code, log_path, note):
                path = log_path or runner.spawn_log(self.dbpath, batch[0], [], note or "")
                db.fail_pending(self.conn, list(batch), exit_code, path, uid=self.state.uid)
                return [PendingFailed(batch)]
            case Log(msg):
                self.log(msg)
                return []
            case Exit(code):
                raise _Exit(code)
        raise TypeError(f"unknown command {cmd!r}")

    def step(self, ev: Event) -> None:
        """Feed one event and run the machine to quiescence."""
        queue: deque[Event] = deque([ev])
        while queue:
            self.state, cmds = update(self.state, self.view(), queue.popleft(), self.clock())
            for cmd in cmds:
                queue.extend(self.perform(cmd))

    # ------------------------------------------------------------ events

    def reap(self) -> list[Event]:
        out: list[Event] = []
        for pid, sp in list(self.children.items()):
            rc = sp.child.poll()
            if rc is None:
                continue
            sp.log.close()
            del self.children[pid]
            out.append(ChildExited(pid, rc))
        return out

    def events(self, sentinel) -> list[Event]:
        """Everything that has happened since the last wakeup, then a Tick."""
        from reserved import sdk

        out: list[Event] = []
        if self.stop_flag and not self.stop_sent:
            self.stop_sent = True
            out.append(StopRequested())
        try:
            sentinel.check()
        except sdk.ReservationExpiredError as exc:
            out.append(SentinelExpired(str(exc)))
        except sdk.DaemonNotRunningError as exc:
            out.append(ReservedGone(str(exc)))
        out += self.reap()
        out.append(Tick())
        return out

    # -------------------------------------------------------------- loop

    def run(self) -> int:
        with runner.sentinel(self.socket_path) as sentinel:
            wake = self._install_signals()
            try:
                if self.listen:
                    self.listener = server.Listener(server.Server(store.LocalStore(self.conn, self.dbpath, self.uid)), self.listen, log=self.log)
                while True:
                    for ev in self.events(sentinel):
                        self.step(ev)
                    self._wait(wake)
            except _Exit as exc:
                return exc.code
            finally:
                self._remove_signals()
                if self.listener:
                    self.listener.close()
                for sp in self.children.values():
                    sp.log.close()

    def _wait(self, wake: int) -> None:
        """Sleep until the timer, a signal, or a CLI request. Requests are
        served here, as the CLI used to serve itself against the database;
        the Tick that follows every wakeup lets the machine see what changed."""
        if self.stop_flag and not self.stop_sent:
            return
        timeout = self.poll if not self.state.stopping else min(self.poll, 0.1)
        fds = [wake, *(self.listener.fds() if self.listener else [])]
        readable, _, _ = select.select(fds, [], [], timeout)
        if wake in readable:
            try:
                while os.read(wake, 4096):
                    pass
            except BlockingIOError:
                pass
        if self.listener:
            self.listener.service([fd for fd in readable if fd != wake])

    def _install_signals(self) -> int:
        r, w = os.pipe()
        os.set_blocking(r, False)
        os.set_blocking(w, False)
        self._old_wakeup = signal.set_wakeup_fd(w)
        self._pipe = (r, w)
        signal.signal(signal.SIGCHLD, lambda *_: None)
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        return r

    def _remove_signals(self) -> None:
        signal.set_wakeup_fd(self._old_wakeup)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for fd in self._pipe:
            os.close(fd)


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def acquire_lock(path: str, uid: int) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        paths.require_private_file(path, uid)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


def main(argv: list[str] | None = None) -> int:
    from reserved import sdk

    try:
        args = docopt(USAGE, argv=sys.argv[1:] if argv is None else argv, version=f"backlogd {__version__}")
    except DocoptExit as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        poll = float(args["--poll"])
        kill_grace = float(args["--kill-grace"])
    except ValueError:
        print("backlogd: --poll and --kill-grace must be numbers", file=sys.stderr)
        return 2
    uid = policy.daemon_uid()
    refusal = policy.startup_refusal(uid)
    if refusal:
        print(f"backlogd: {refusal}", file=sys.stderr)
        return 1
    dbpath = paths.db_path(args["--db"])
    listen = paths.socket_path(args["--listen"])
    try:
        paths.ensure_dirs(dbpath, uid)
        paths.require_private_dir(os.path.dirname(os.path.abspath(listen)), uid)
        lock_fd = acquire_lock(paths.lock_path(dbpath), uid)
    except BlockingIOError:
        print(f"backlogd: another backlogd holds {paths.lock_path(dbpath)}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"backlogd: {exc}", file=sys.stderr)
        return 1
    try:
        conn = db.open_db(dbpath)
        try:
            shell = Shell(
                conn, dbpath, uid=uid, listen=listen, socket_path=args["--socket"],
                trace=bool(args["-t"]), poll=poll, kill_grace=kill_grace,
            )
            shell.sweep()
            try:
                return shell.run()
            except sdk.DaemonNotRunningError as exc:
                print(f"backlogd: reserved unavailable: {exc}", file=sys.stderr)
                return 1
            except OSError as exc:
                print(f"backlogd: {exc}", file=sys.stderr)
                return 1
        finally:
            conn.close()
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
