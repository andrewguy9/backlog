import io
import os

import pytest

from backlog import cli, db
from backlog.model import ByType, State

UID = os.getuid()  # whose rows these tests create and read


def run(*argv, stdin=None):
    out, err = io.StringIO(), io.StringIO()
    rc = cli.main(list(argv), out, err, stdin)
    return rc, out.getvalue(), err.getvalue()


@pytest.fixture
def t(served, no_constraint_check):
    rc, out, err = run("type", "create", "t", "type=cpu", "-n", "2", "--", "echo", "{}")
    assert rc == 0, err
    return "t"


def test_script_after_dashes_is_kept_verbatim(served, no_constraint_check):
    """docopt stops reading options at --, so the script's own flags and even a
    second -- reach the type untouched. Scripts need that: `sh -c ... -- {}`."""
    rc, _, err = run("type", "create", "t", "type=cpu", "--", "sh", "-c", "echo --priority $1", "--", "{}")
    assert rc == 0, err
    rc, out, _ = run("type", "show", "t")
    assert "sh -c 'echo --priority $1' -- {}" in out


def test_type_create_errors(served, no_constraint_check):
    assert run("type", "create", "t", "type=cpu")[0] == 2  # no script: a usage error, the pattern requires -- <script>...
    assert run("type", "create", "t", "type=cpu", "--")[0] == 2  # an empty script is one too
    assert run("type", "create", "t", "type=cpu", "-n", "3", "-N", "2", "--", "echo", "{}")[0] == 1
    assert run("type", "create", "t", "type=cpu", "-n", "2", "--", "echo", "pre-{}")[0] == 1
    assert run("type", "create", "t", "type=cpu", "--venv", "/nonexistent", "--", "echo")[0] == 1
    assert run("type", "create", "t", "type=cpu", "--", "echo")[0] == 0
    rc, _, err = run("type", "create", "t", "type=cpu", "--", "echo")
    assert rc == 1 and "use --replace" in err
    assert run("type", "create", "--replace", "t", "type=cpu", "--", "echo", "x")[0] == 0
    rc, out, _ = run("type", "show", "t")
    assert "echo x" in out


def test_type_list_and_show(t):
    rc, out, _ = run("type", "list")
    assert out.startswith("t  type=cpu  N=1  x2  echo {}")
    rc, out, _ = run("type", "show", "t")
    assert "2 tasks per command line" in out
    assert run("type", "show", "nope")[0] == 1


def test_task_create_async_and_status(t):
    rc, out, _ = run("task", "create", "--async", "t", "a", "b", "c")
    assert rc == 0
    sid = out.strip()
    assert len(sid) == 36 and out.count("\n") == 1
    rc, out, _ = run("task", "status", "t")
    assert [l.split()[1] for l in out.splitlines()] == ["a", "b", "c"]
    rc, out2, _ = run("task", "status", "-s", sid[:8])
    assert out2 == out
    rc, out, _ = run("task", "create", "--async", "t", "--", "--weird", "-x")
    assert rc == 0
    rc, out, _ = run("task", "status", "--pending", "t")
    assert "--weird" in out and "-x" in out


def test_dry_run_writes_nothing(t):
    rc, out, _ = run("task", "create", "--dry-run", "t", "a", "b", "c")
    assert rc == 0
    assert "echo a b\necho c" in out
    assert run("task", "status", "t")[1] == ""


def test_remainder_and_stdin(served, no_constraint_check):
    run("type", "create", "pairs", "type=cpu", "-N", "2", "--", "cp", "{}")
    rc, _, err = run("task", "create", "--async", "pairs", "a", "b", "c")
    assert rc == 1 and "3 inputs do not divide into tasks of 2 arguments" in err
    rc, out, _ = run("task", "create", "--async", "pairs", stdin=io.StringIO("a\nb\nc\nd\n"))
    assert rc == 0
    rc, out, _ = run("task", "status", "pairs")
    assert [l.split()[1:3] for l in out.splitlines()] == [["a", "b"], ["c", "d"]]
    rc, out, _ = run("task", "create", "--async", "--colsep", r"\t", "pairs", stdin=io.StringIO("x\ty\n"))
    assert rc == 0


def test_same_glob_twice_is_two_submissions(t, served):
    run("task", "create", "--async", "t", "a")
    run("task", "create", "--async", "t", "a")
    assert run("task", "status", "t")[1].count("\n") == 2
    assert run("submission", "list")[1].count("\n") == 2
    assert run("submission", "list", "t")[1].count("\n") == 2
    import pwd

    me = pwd.getpwuid(os.getuid()).pw_name
    assert all(l.split()[2] == me for l in run("submission", "list")[1].splitlines())
    # the name came from the daemon's peer credentials, not from anything the CLI sent
    assert all(s.uid == os.getuid() for s in (db.get_submission(served.conn, r["id"], uid=UID) for r in served.list_submissions()))
    assert run("submission", "list", "nope")[0] == 1


def test_cancel_resubmit_clear(t, dbpath):
    run("task", "create", "--async", "t", "a", "b")
    conn = db.open_db(dbpath)
    a, b = db.tasks(conn, ByType("t"), uid=UID)
    db.try_claim(conn, [a], 1, "/l", uid=UID)
    rc, out, _ = run("task", "cancel", "t")
    assert f"{a.id[:8]}  a  cancel requested" in out and f"{b.id[:8]}  b  cancelled" in out
    db.finish(conn, [(a, State.CANCELLED, None, 15)], uid=UID)
    rc, out, _ = run("task", "resubmit", b.id[:8])
    assert rc == 0 and "pending (solo)" in out
    rc, out, _ = run("task", "resubmit", "--batch", "t")  # a is cancelled -> pending, not solo
    assert "pending" in out and "solo" not in out
    rc, out, err = run("task", "resubmit", a.id[:8])  # now pending: refused
    assert rc == 1 and "only failed or cancelled" in err
    rc, out, err = run("task", "cancel", "zzzz", b.id[:8])
    assert rc == 1 and "no task matches 'zzzz'" in err and f"{b.id[:8]}  b  cancelled" in out
    rc, out, _ = run("task", "clear", "--cancelled", "t")
    assert out.strip().startswith(b.id[:8])
    assert len(db.tasks(conn, ByType("t"), uid=UID)) == 1
    conn.close()


def test_logs(t, dbpath):
    from backlog import paths

    run("task", "create", "--async", "t", "a")
    conn = db.open_db(dbpath)
    (a,) = db.tasks(conn, ByType("t"), uid=UID)
    rc, _, err = run("task", "logs", a.id[:8])
    assert rc == 1 and "no log yet" in err
    p1 = paths.log_path(dbpath, a.id, 11)
    open(p1, "w").write("first run\n")
    db.try_claim(conn, [a], 11, p1, uid=UID)
    db.finish(conn, [(a, State.FAILURE, 1, None)], uid=UID)
    rc, out, _ = run("task", "logs", a.id[:8])
    assert out == "first run\n"
    db.resubmit(conn, ByType("t"), None, False, uid=UID)
    p2 = paths.log_path(dbpath, a.id, 12)
    open(p2, "w").write("second run\n")
    os.utime(p1, (1, 1))
    db.try_claim(conn, [a], 12, p2, uid=UID)
    db.finish(conn, [(a, State.SUCCESS, 0, None)], uid=UID)
    rc, out, _ = run("task", "logs", "--all", a.id[:8])
    assert out.index("first run") < out.index("second run")
    assert out.count("==>") == 2
    run("task", "clear", "t")
    assert not os.path.exists(p1) and not os.path.exists(p2)
    conn.close()


def test_usage_error_and_version(home):
    assert run("bogus")[0] == 2
    assert run("task", "status", "--venv=x", "t")[0] == 2
    rc, out, _ = run("--version")
    assert rc == 0
