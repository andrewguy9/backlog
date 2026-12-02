import os
import signal
import time

import pytest

from backlog import db
from backlog.daemon import Daemon
from backlog.model import BySubmission, ByType, State
from tests.conftest import make_type


@pytest.fixture
def daemon(conn, dbpath, backend, no_constraint_check):
    import io

    return Daemon(conn, dbpath, backend, poll=0.01, kill_grace=0.5, sleep=lambda s: time.sleep(min(s, 0.01)),
                  err=io.StringIO())


def drain(d, timeout=10.0):
    """Run passes until nothing is pending or running."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        d.handle_cancels()
        d.reap()
        did = d.launch_one()
        pending = d.conn.execute("SELECT COUNT(*) FROM tasks WHERE state IN ('pending','in_progress')").fetchone()[0]
        if not pending and not d.running:
            return
        if not did:
            time.sleep(0.02)
    raise AssertionError("queue did not drain")


def states(conn, sel):
    return [(t.args, t.state, t.exit_code, t.signal) for t in db.tasks(conn, sel)]


def test_batch_runs_and_exit_codes(daemon, conn, backend):
    t = make_type("t", script=["sh", "-c", 'for a in "$@"; do [ "$a" = bad ] && exit 7; done; exit 0', "w", "{}"], max_args=2)
    db.put_type(conn, t, False)
    sid = db.create_submission(conn, t, os.getcwd(), [["a"], ["bad"], ["c"]])
    drain(daemon)
    assert states(conn, BySubmission(sid)) == [
        (["a"], State.FAILURE, 7, None), (["bad"], State.FAILURE, 7, None), (["c"], State.SUCCESS, 0, None),
    ]
    assert [args for _, args in backend.launched] == [["sh", "-c", t.script[2], "w", "a", "bad"], ["sh", "-c", t.script[2], "w", "c"]]
    a, bad, c = db.tasks(conn, BySubmission(sid))
    assert a.log == bad.log and a.log != c.log
    assert open(a.log).read().startswith("sh -c ")
    # resubmit without --batch: each runs alone, one log file per run
    db.resubmit(conn, BySubmission(sid), None, batch=False)
    drain(daemon)
    assert len(backend.launched) == 4
    assert states(conn, BySubmission(sid))[0] == (["a"], State.SUCCESS, 0, None)
    assert len([p for p in os.listdir(os.path.dirname(a.log)) if p.startswith(a.id)]) == 2


def test_refused_then_granted(daemon, conn, backend):
    db.put_type(conn, make_type("t", script=["true"]), False)
    db.create_submission(conn, make_type("t"), os.getcwd(), [["x"]])
    backend.refuse = 2
    assert daemon.launch_one() is False
    assert daemon.launch_one() is False
    assert daemon.launch_one() is True
    assert backend.reserve_calls == 3
    drain(daemon)
    assert states(conn, ByType("t"))[0][1] == State.SUCCESS


def test_daemon_gone_is_fatal(daemon, conn, backend):
    db.put_type(conn, make_type("t", script=["true"]), False)
    db.create_submission(conn, make_type("t"), os.getcwd(), [["x"]])
    backend.gone = True
    assert daemon.run() == 1
    assert "reserved unavailable" in daemon.fatal
    assert states(conn, ByType("t"))[0][1] == State.PENDING


def test_sentinel_expiry_is_fatal(daemon, backend):
    backend.expired = True
    assert daemon.run() == 1
    assert "restarted" in daemon.fatal


def test_spawn_failures(daemon, conn):
    db.put_type(conn, make_type("nf", script=["/no/such/binary", "{}"]), False)
    db.put_type(conn, make_type("np", script=["/etc", "{}"]), False)  # a directory: PermissionError
    db.create_submission(conn, make_type("nf"), os.getcwd(), [["x"]])
    db.create_submission(conn, make_type("np"), os.getcwd(), [["y"]])
    drain(daemon)
    (nf,) = db.tasks(conn, ByType("nf"))
    (np_,) = db.tasks(conn, ByType("np"))
    assert (nf.state, nf.exit_code) == (State.FAILURE, 127)
    assert (np_.state, np_.exit_code) == (State.FAILURE, 126)
    assert "command not found" in open(nf.log).read()


def test_missing_cwd_fails_126(daemon, conn, tmp_path):
    db.put_type(conn, make_type("t", script=["true"]), False)
    db.create_submission(conn, make_type("t"), str(tmp_path / "gone"), [["x"]])
    drain(daemon)
    (t,) = db.tasks(conn, ByType("t"))
    assert (t.state, t.exit_code) == (State.FAILURE, 126)


def test_cancel_running_batch_returns_mates_to_pending(daemon, conn):
    t = make_type("t", script=["sh", "-c", "sleep 30", "w", "{}"], max_args=2)
    db.put_type(conn, t, False)
    sid = db.create_submission(conn, t, os.getcwd(), [["a"], ["b"]])
    assert daemon.launch_one() is True
    a, b = db.tasks(conn, BySubmission(sid))
    assert a.state == b.state == State.IN_PROGRESS
    db.cancel_rows(conn, [a])
    daemon.handle_cancels()
    deadline = time.monotonic() + 5
    while daemon.running and time.monotonic() < deadline:
        daemon.reap()
        time.sleep(0.02)
    a, b = db.tasks(conn, BySubmission(sid))
    assert (a.state, a.signal) == (State.CANCELLED, signal.SIGTERM)
    assert (b.state, b.pid, b.cancel_requested) == (State.PENDING, None, False)
    assert b.log is not None  # partial run stays readable


def test_cancel_escalates_to_sigkill(daemon, conn):
    t = make_type("t", script=["sh", "-c", "trap '' TERM; sleep 30", "w", "{}"])
    db.put_type(conn, t, False)
    db.create_submission(conn, t, os.getcwd(), [["a"]])
    daemon.launch_one()
    (a,) = db.tasks(conn, ByType("t"))
    db.cancel_rows(conn, [a])
    time.sleep(0.2)  # let sh install the trap
    daemon.handle_cancels()  # TERM, ignored
    deadline = time.monotonic() + 5
    while daemon.running and time.monotonic() < deadline:
        daemon.handle_cancels()
        daemon.reap()
        time.sleep(0.05)
    (a,) = db.tasks(conn, ByType("t"))
    assert (a.state, a.signal) == (State.CANCELLED, signal.SIGKILL)


def test_claim_race_kills_child(daemon, conn, backend):
    db.put_type(conn, make_type("t", script=["sleep", "30"]), False)
    db.create_submission(conn, make_type("t"), os.getcwd(), [["x"]])
    (x,) = db.tasks(conn, ByType("t"))
    real_head = db.head

    def racing_head(c):
        h = real_head(c)
        db.cancel_rows(c, [h])  # a CLI cancel lands between select and claim
        return h

    from backlog import daemon as dmod

    original = dmod.db.head
    dmod.db.head = racing_head
    try:
        assert daemon.launch_one() is True
    finally:
        dmod.db.head = original
    assert daemon.running == []
    assert len(backend.launched) == 1
    (x,) = db.tasks(conn, ByType("t"))
    assert x.state == State.CANCELLED


def test_sweep_and_shutdown(daemon, conn, dbpath):
    from backlog import paths

    db.put_type(conn, make_type("t", script=["sleep", "30"]), False)
    db.create_submission(conn, make_type("t"), os.getcwd(), [["a"], ["b"]])
    a, b = db.tasks(conn, ByType("t"))
    log = paths.log_path(dbpath, a.id, 1)
    open(log, "w").write("x\n")
    db.try_claim(conn, [a], 1, log)
    daemon.sweep()
    a = db.get_task(conn, a.id)
    assert (a.state, a.exit_code) == (State.FAILURE, None)
    assert "orphaned by daemon restart" in open(log).read()
    # shutdown kills a running child and records failure
    assert daemon.launch_one() is True
    daemon.request_stop()
    assert daemon.run() == 0
    b = db.get_task(conn, b.id)
    assert (b.state, b.signal) == (State.FAILURE, signal.SIGTERM)
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE state='in_progress'").fetchone()[0] == 0


def test_priority_and_cwd_batching(daemon, conn, backend):
    t = make_type("t", script=["echo", "{}"], max_args=10)
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/", [["a"], ["b"]])
    db.create_submission(conn, t, "/tmp", [["c"]])
    db.create_submission(conn, t, "/", [["d"]])
    drain(daemon)
    assert [args[1:] for _, args in backend.launched] == [["a", "b", "d"], ["c"]]


def test_venv_env(daemon, conn, tmp_path, backend):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    t = make_type("t", script=["sh", "-c", 'echo "$VIRTUAL_ENV|$PATH"'], venv=str(venv))
    db.put_type(conn, t, False)
    db.create_submission(conn, t, os.getcwd(), [["x"]])
    drain(daemon)
    (x,) = db.tasks(conn, ByType("t"))
    line = open(x.log).read().splitlines()[1]
    assert line.startswith(f"{venv}|{venv}/bin:")
