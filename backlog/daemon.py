"""backlogd: the scheduler loop (PLAN section 7)."""

from __future__ import annotations

import fcntl
import os
import signal
import sys
import time
from collections.abc import Callable
from typing import IO

from docopt import DocoptExit, docopt

from backlog import __version__, db, paths, runner, script
from backlog.model import State, Task
from backlog.runner import Backend, Running, SpawnFailure

USAGE = """backlogd

Usage:
    backlogd [-t] [--db=<path>] [--poll=<seconds>] [--socket=<path>]
    backlogd (-h | --help)
    backlogd --version

Options:
    -t                  Echo each command line to stderr as it starts.
    --db=<path>         SQLite database. Defaults to BACKLOG_DB or the data dir.
    --poll=<seconds>    Seconds between scheduler passes [default: 1].
    --socket=<path>     reserved socket; passed through to the SDK.
"""

KILL_GRACE = 10.0


class Daemon:
    def __init__(
        self, conn, dbpath: str, backend: Backend, *, trace: bool = False, poll: float = 1.0,
        kill_grace: float = KILL_GRACE, sleep: Callable[[float], None] = time.sleep, err: IO[str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conn = conn
        self.dbpath = dbpath
        self.backend = backend
        self.trace = trace
        self.poll = poll
        self.kill_grace = kill_grace
        self.sleep = sleep
        self.clock = clock
        self.err = err or sys.stderr
        self.running: list[Running] = []
        self.stopping = False
        self.fatal: str | None = None

    def log(self, msg: str) -> None:
        print(f"backlogd: {msg}", file=self.err, flush=True)

    # ------------------------------------------------------------ startup

    def sweep(self) -> None:
        orphans = db.sweep_orphans(self.conn)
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
        self.stopping = True

    # ------------------------------------------------------------ one pass

    def launch_one(self) -> bool:
        """Try to start the head of the queue. True if the pass did work."""
        head = db.head(self.conn)
        if head is None:
            return False
        t = db.get_type(self.conn, head.type)
        if t is None:
            db.fail_pending(self.conn, [head], 126, None)
            return True
        parsed = script.parse_script(t.script)
        per = t.tasks_per_invocation()
        mates = db.batch_mates(self.conn, head, None if per is None else per - 1)
        batch = [head, *mates]
        n = script.fit_batch(parsed, [x.args for x in batch])
        if n == 1 and len(batch) >= 1 and not script.fits(parsed, [head.args]):
            log, path = runner.open_log(self.dbpath, head, "spawn", [], "arguments exceed ARG_MAX even alone")
            log.close()
            db.fail_pending(self.conn, [head], 126, path)
            self.log(f"task {head.id[:8]} exceeds ARG_MAX; marked failed")
            return True
        batch = batch[:n]
        try:
            result = runner.launch(t, batch, self.backend, self.dbpath, trace=self.trace, err=self.err)
        except runner.Refused:
            return False
        except runner.Gone as exc:
            self.fatal = f"reserved unavailable: {exc}"
            self.stopping = True
            return False
        if isinstance(result, SpawnFailure):
            db.fail_pending(self.conn, result.tasks, result.exit_code, result.log_path)
            self.log(f"task {head.id[:8]} failed to start (exit {result.exit_code})")
            return True
        if not db.try_claim(self.conn, batch, result.child.pid, result.log_path):
            # A CLI clear/cancel raced us between select and launch.
            self._killpg(result.child, signal.SIGKILL)
            result.child.wait()
            result.log.close()
            return True
        self.running.append(result)
        return True

    def handle_cancels(self) -> None:
        wanted = db.cancel_requested_rowids(self.conn)
        if not wanted:
            return
        now = self.clock()
        for r in self.running:
            if not any(t.rowid in wanted for t in r.tasks):
                continue
            if r.cancel_sent_at is None:
                self._killpg(r.child, signal.SIGTERM)
                r.cancel_sent_at = now
            elif now - r.cancel_sent_at > self.kill_grace:
                self._killpg(r.child, signal.SIGKILL)

    def reap(self) -> None:
        for r in list(self.running):
            rc = r.child.poll()
            if rc is None:
                continue
            exit_code, sig = (rc, None) if rc >= 0 else (None, -rc)
            current = {t.rowid: t for t in db.tasks_by_rowid(self.conn, [t.rowid for t in r.tasks])}
            any_cancel = any(t.cancel_requested for t in current.values())
            outcomes = []
            for t in r.tasks:
                cur = current.get(t.rowid)
                if cur is None or cur.state != State.IN_PROGRESS:
                    continue  # cleared or otherwise moved under us; nothing to record
                if cur.cancel_requested:
                    state = State.CANCELLED
                elif any_cancel:
                    state = State.PENDING
                else:
                    state = State.SUCCESS if rc == 0 else State.FAILURE
                outcomes.append((cur, state, exit_code, sig))
            db.finish(self.conn, outcomes)
            r.log.close()
            self.running.remove(r)

    # ------------------------------------------------------------ loop

    def run(self) -> int:
        with self.backend.sentinel() as sentinel:
            while not self.stopping:
                try:
                    sentinel.check()
                except self.backend.Expired as exc:
                    self.fatal = f"reserved restarted: {exc}"
                    break
                self.handle_cancels()
                self.reap()
                if self.stopping:
                    break
                if not self.launch_one():
                    self.sleep(self.poll)
            self.shutdown()
        if self.fatal:
            self.log(self.fatal)
            return 1
        return 0

    def shutdown(self) -> None:
        self.stopping = True
        if not self.running:
            return
        self.log(f"stopping; terminating {len(self.running)} running process group(s)")
        for r in self.running:
            self._killpg(r.child, signal.SIGTERM)
        deadline = self.clock() + self.kill_grace
        while self.running and self.clock() < deadline:
            self.reap()
            if self.running:
                self.sleep(0.1)
        for r in self.running:
            self._killpg(r.child, signal.SIGKILL)
        while self.running:
            self.reap()
            if self.running:
                self.sleep(0.1)

    @staticmethod
    def _killpg(child, sig: signal.Signals) -> None:
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                child.send_signal(sig)
            except ProcessLookupError:
                pass


def acquire_lock(path: str) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise
    return fd


def main(argv: list[str] | None = None) -> int:
    try:
        args = docopt(USAGE, argv=sys.argv[1:] if argv is None else argv, version=f"backlogd {__version__}")
    except DocoptExit as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        poll = float(args["--poll"])
    except ValueError:
        print("backlogd: --poll must be a number", file=sys.stderr)
        return 2
    dbpath = paths.db_path(args["--db"])
    paths.ensure_dirs(dbpath)
    try:
        lock_fd = acquire_lock(paths.lock_path(dbpath))
    except BlockingIOError:
        print(f"backlogd: another backlogd holds {paths.lock_path(dbpath)}", file=sys.stderr)
        return 1
    conn = db.open_db(dbpath)
    backend = runner.ReservedBackend(args["--socket"])
    d = Daemon(conn, dbpath, backend, trace=bool(args["-t"]), poll=poll)
    d.sweep()
    signal.signal(signal.SIGTERM, d.request_stop)
    signal.signal(signal.SIGINT, d.request_stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        return d.run()
    except backend.Gone as exc:
        print(f"backlogd: reserved unavailable: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
