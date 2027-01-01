import io
import os

import pytest

from backlog import db, watch
from backlog.store import LocalStore
from backlog.model import BySubmission, ByType, State
from tests.conftest import make_type

ME = os.getuid()  # the watcher is a client; what it watches must be its own


class Steps:
    """Drives the watcher's sleep: run `actions[i]` on the i-th sleep, raise after."""

    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0

    def __call__(self, _):
        if not self.actions:
            raise AssertionError("watcher slept with nothing left to happen")
        self.calls += 1
        self.actions.pop(0)()


def finish(conn, task, state, code=None, sig=None):
    db.try_claim(conn, [task], 9, "/l", uid=ME)
    db.finish(conn, [(task, state, code, sig)], uid=ME)


def test_submission_watch(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=ME)
    sid = db.create_submission(conn, t, "/a", [["a"], ["b"], ["c"]], uid=ME)
    a, b, c = db.tasks(conn, BySubmission(sid), uid=ME)
    finish(conn, a, State.SUCCESS, 0)
    out = io.StringIO()
    steps = Steps([lambda: finish(conn, b, State.FAILURE, 3), lambda: finish(conn, c, State.CANCELLED, None, 15)])
    rc = watch.run(LocalStore(conn, "", ME), BySubmission(sid), out, io.StringIO(), sleep=steps)
    lines = out.getvalue().splitlines()
    assert lines[0].startswith(f"[1/3]  {a.id[:8]}  a  success")
    assert lines[1].startswith(f"[2/3]  {b.id[:8]}  b  failure  exit=3")
    assert lines[2].startswith(f"[3/3]  {c.id[:8]}  c  cancelled")
    assert lines[3] == "1 succeeded, 2 failed"
    assert rc == 2


def test_counter_width_and_exit_cap(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=ME)
    sid = db.create_submission(conn, t, "/a", [[str(i)] for i in range(300)], uid=ME)
    for x in db.tasks(conn, BySubmission(sid), uid=ME):
        finish(conn, x, State.FAILURE, 1)
    out = io.StringIO()
    rc = watch.run(LocalStore(conn, "", ME), BySubmission(sid), out, sleep=Steps([]))
    assert out.getvalue().splitlines()[0].startswith("[  1/300]")
    assert rc == 254


def test_detach(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=ME)
    sid = db.create_submission(conn, t, "/a", [["a"]], uid=ME)
    err = io.StringIO()

    def interrupt(_):
        raise KeyboardInterrupt

    rc = watch.run(LocalStore(conn, "", ME), BySubmission(sid), io.StringIO(), err, sleep=interrupt)
    assert rc == 130
    assert f"backlog task watch -s {sid[:8]}" in err.getvalue()
    assert f"backlog task cancel -s {sid[:8]}" in err.getvalue()


def test_type_watch_grows_and_skips_history(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=ME)
    old = db.create_submission(conn, t, "/a", [["old"]], uid=ME)
    (o,) = db.tasks(conn, BySubmission(old), uid=ME)
    finish(conn, o, State.SUCCESS, 0)
    s1 = db.create_submission(conn, t, "/a", [["a"]], uid=ME)
    (a,) = db.tasks(conn, BySubmission(s1), uid=ME)
    out, err = io.StringIO(), io.StringIO()
    holder = {}

    def add_more():
        sid = db.create_submission(conn, t, "/a", [[str(i)] for i in range(9)], uid=ME)
        holder["new"] = db.tasks(conn, BySubmission(sid), uid=ME)
        finish(conn, a, State.SUCCESS, 0)

    def finish_rest():
        for x in holder["new"]:
            finish(conn, x, State.SUCCESS, 0)

    rc = watch.run(LocalStore(conn, "", ME), ByType("t"), out, err, sleep=Steps([add_more, finish_rest]))
    lines = out.getvalue().splitlines()
    assert "old" not in out.getvalue()
    assert lines[0].startswith("[ 1/10]")  # total grew to 10 before the first report
    assert lines[-1] == "10 succeeded, 0 failed"
    assert rc == 0


def test_type_watch_nothing_pending(conn):
    db.put_type(conn, make_type(), False, uid=ME)
    out = io.StringIO()
    assert watch.run(LocalStore(conn, "", ME), ByType("t"), out, sleep=Steps([])) == 0
    assert out.getvalue() == "t: nothing pending\n"


def test_type_watch_detach_message(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=ME)
    db.create_submission(conn, t, "/a", [["a"]], uid=ME)
    err = io.StringIO()

    def interrupt(_):
        raise KeyboardInterrupt

    assert watch.run(LocalStore(conn, "", ME), ByType("t"), io.StringIO(), err, sleep=interrupt) == 130
    assert "backlog task watch t to reattach, backlog task cancel t" in err.getvalue()
