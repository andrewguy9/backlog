"""The imperative shell, end to end: a real reserved (cpu-only), a real
backlogd, the real CLI. Everything stateful is tested here and only here."""

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow

BIN = os.path.dirname(sys.executable)
RESERVED = os.path.join(BIN, "reserved")
BACKLOGD = os.path.join(BIN, "backlogd")
BACKLOG = os.path.join(BIN, "backlog")
STATUS = os.path.join(BIN, "reserve-status")

SH_BAD = 'for a in "$@"; do [ "$a" = bad ] && exit 7; done; exit 0'


def wait_for(pred, timeout=10.0, every=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(every)
    return False


class Stack:
    """One reserved and one backlogd in a temp dir, with a short relative socket."""

    def __init__(self, root, ram=256):
        self.root = root
        (root / "cpu.json").write_text(json.dumps({"devices": [{"name": "cpu", "type": "cpu", "ram": ram, "threads": 4}]}))
        self.env = dict(os.environ, BACKLOG_HOME=str(root / "home"), BACKLOG_SOCKET="./b.sock", RESERVED_SOCKET="./r.sock",
                        PYTHONPATH=os.pathsep.join(filter(None, (str(Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH")))))
        self.rsv = None
        self.bld = None
        self.start_reserved()
        self.start_backlogd()

    def start_reserved(self):
        sock = self.root / "r.sock"
        if sock.exists():
            sock.unlink()  # left behind by a killed reserved
        self.rsv = subprocess.Popen([RESERVED, "--config", "cpu.json", "--socket", "./r.sock"], cwd=self.root, env=self.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_for(lambda: (self.root / "r.sock").exists())

    def start_backlogd(self, *extra):
        self.err = open(self.root / "backlogd.err", "a+")
        self.bld = subprocess.Popen([BACKLOGD, "--poll", "0.1", "--kill-grace", "0.5", "-t", *extra], cwd=self.root, env=self.env,
                                    stderr=self.err)
        assert wait_for(lambda: (self.root / "b.sock").exists() or self.bld.poll() is not None)
        assert self.bld.poll() is None, self.stderr()

    def stderr(self):
        self.err.flush()
        return open(self.root / "backlogd.err").read()

    def cli(self, *args, **kw):
        return subprocess.run([BACKLOG, *args], cwd=self.root, env=self.env, capture_output=True, text=True, **kw)

    def ok(self, *args):
        r = self.cli(*args)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout

    def status(self, *args):
        return self.cli("task", "status", *args).stdout

    def rows(self, *args):
        """(args, state) per line of task status."""
        out = []
        for line in self.status(*args).splitlines():
            parts = line.split()
            out.append((parts[1], parts[2]))
        return out

    def db(self, sql, params=None):
        import sqlite3

        c = sqlite3.connect(self.root / "home" / "backlog.db")
        try:
            rows = c.execute(sql, params or {}).fetchall()
            c.commit()
        finally:
            c.close()
        return rows

    def db_rows(self, type_name):
        """(args, state) straight from sqlite, for assertions after the daemon has exited."""
        return [(json.loads(a)[0], s) for a, s in self.db(
            "SELECT args, state FROM tasks WHERE type = :type ORDER BY rowid", {"type": type_name})]

    def signal_of(self, args):
        (sig,) = self.db("SELECT signal FROM tasks WHERE args = :args", {"args": json.dumps([args], separators=(",", ":"))})[0]
        return sig

    def stop(self):
        for p in (self.bld, self.rsv):
            if p and p.poll() is None:
                p.kill()
                p.wait()
        self.err.close()


@pytest.fixture
def stack(tmp_path):
    if not (os.path.exists(RESERVED) and os.path.exists(BACKLOGD)):
        pytest.skip("reserved/backlogd not installed in this interpreter's bin")
    s = Stack(tmp_path)
    yield s
    s.stop()


@contextmanager
def following(stack, *args):
    """A real CLI with separately opened output readers, so reads cannot seek its stdout."""
    name = uuid.uuid4().hex
    output, errors = stack.root / f"{name}.out", stack.root / f"{name}.err"
    with output.open("w") as out, errors.open("w") as err:
        proc = subprocess.Popen([BACKLOG, *args], cwd=stack.root, env=stack.env, stdout=out, stderr=err)
        try:
            yield proc, output, errors
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def test_follow_detach_and_reattach_preserve_running_job_and_split_utf8(stack):
    gate = stack.root / "release"
    code = (
        'import os,sys,time; from pathlib import Path; '
        'print("before-stdout"); print("before-stderr", file=sys.stderr); '
        'deadline=time.monotonic()+10\n'
        'while not Path("release").exists() and time.monotonic()<deadline: time.sleep(.02)\n'
        'os.write(1, b"\\xe2"); time.sleep(.3); os.write(1, b"\\x82\\xac\\n"); '
        'print("after-stdout"); print("after-stderr", file=sys.stderr)'
    )
    stack.ok("type", "create", "live", "type=cpu,ram=256", "--", sys.executable, "-c", code)
    stack.ok("task", "create", "--async", "live", "x")
    tid = stack.status("live").split()[0]
    try:
        with following(stack, "task", "logs", "-f", tid) as (proc, output, errors):
            assert wait_for(lambda: "before-stdout\nbefore-stderr\n" in output.read_text())
            assert stack.rows("live") == [("x", "in_progress")]
            proc.send_signal(signal.SIGINT)
            assert proc.wait(timeout=5) == 130
            assert "to reattach" in errors.read_text()
            assert stack.rows("live") == [("x", "in_progress")]
        # A fresh follower replays the same file, then sees writes after EOF.
        with following(stack, "task", "logs", "--follow", tid) as (proc, output, errors):
            assert wait_for(lambda: "before-stdout\nbefore-stderr\n" in output.read_text())
            gate.touch()
            assert wait_for(lambda: "€\nafter-stdout\nafter-stderr\n" in output.read_text())
            assert wait_for(lambda: stack.rows("live") == [("x", "success")])
            assert proc.poll() is None  # ordinary tail -f semantics after completion
            proc.send_signal(signal.SIGINT)
            assert proc.wait(timeout=5) == 130
            assert "\ufffd" not in output.read_text()
        assert "after-stdout\nafter-stderr" in stack.ok("task", "logs", tid)
    finally:
        gate.touch()


def test_create_follow_discovers_queued_runs_and_reads_shared_batch_once(stack):
    code = ('import sys,time; print("begin:"+",".join(sys.argv[1:])); '
            'time.sleep(.7); print("done:"+",".join(sys.argv[1:]))')
    stack.ok("type", "create", "multi", "-n", "2", "type=cpu,ram=256", "--",
             sys.executable, "-c", code, "{}")
    with following(stack, "task", "create", "-f", "multi", "one", "two", "three") as (proc, output, errors):
        assert wait_for(lambda: "done:three\n" in output.read_text())
        text = output.read_text()
        assert text.startswith("submission ") and ", 3 tasks\n" in text
        assert text.count("begin:one,two\n") == 1
        assert text.count("done:one,two\n") == 1
        assert text.count("==>") == 2  # two runs, three tasks
        assert wait_for(lambda: all(state == "success" for _, state in stack.rows("multi")))
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=5) == 130
        assert "backlog task logs -f -s " in errors.read_text()
    sid = stack.ok("submission", "list", "multi").split()[0]
    with following(stack, "task", "logs", "-f", "-s", sid) as (proc, output, _):
        assert wait_for(lambda: "done:three\n" in output.read_text())
        assert output.read_text().count("begin:one,two\n") == 1


def test_repeated_spawn_failures_preserve_logs(stack):
    stack.ok("type", "create", "missing", "type=cpu,ram=1", "--", "/no/such/backlog-command")
    assert stack.cli("task", "create", "missing", "x").returncode == 1
    tid = stack.status("missing").split()[0]
    first = stack.db("SELECT log FROM tasks")[0][0]
    stack.ok("task", "resubmit", tid)
    assert wait_for(lambda: stack.rows("missing") == [("x", "failure")])
    second = stack.db("SELECT log FROM tasks")[0][0]
    assert first != second and Path(first).exists() and Path(second).exists()
    assert stack.ok("task", "logs", "--all", tid).count("backlogd: command not found:") == 2


@pytest.mark.parametrize("unbuffered", [None, "0"])
def test_runner_closes_parent_log_descriptors_and_preserves_explicit_environment(stack, unbuffered, monkeypatch):
    from backlog import db, paths, runner
    from backlog.model import ByType
    from tests.conftest import make_type

    monkeypatch.chdir(stack.root)  # keep the Unix socket path below the platform limit
    path = str(stack.root / "direct" / "backlog.db")
    paths.ensure_dirs(path)
    conn = db.open_db(path)  # a separate queue, not served by the running daemon
    code = ('import os,sys,time; time.sleep(.3); '
            'print("unbuffered="+os.environ["PYTHONUNBUFFERED"]); '
            'print("stdin="+repr(sys.stdin.read())); print("stderr", file=sys.stderr)')
    recipe = make_type(script=[sys.executable, "-c", code], requirements="type=cpu,ram=1")
    db.put_type(conn, recipe, False)
    db.create_submission(conn, recipe, str(stack.root), [["x"]])
    (task,) = db.tasks(conn, ByType("t"))
    env = dict(stack.env)
    env.pop("PYTHONUNBUFFERED", None)
    if unbuffered is not None:
        env["PYTHONUNBUFFERED"] = unbuffered
    spawned = None
    try:
        spawned = runner.launch(recipe, [task], path, "r.sock", environ=env)
        assert isinstance(spawned, runner.Spawned)
        stat = os.stat(spawned.log_path)
        for fd in os.listdir("/dev/fd"):
            try:
                opened = os.fstat(int(fd))
            except OSError:
                continue
            assert (opened.st_dev, opened.st_ino) != (stat.st_dev, stat.st_ino)
        assert spawned.child.wait(timeout=5) == 0
        text = Path(spawned.log_path).read_text()
        assert "unbuffered=" + (unbuffered or "1") in text
        assert "stdin=''" in text and "stderr\n" in text
        assert stat.st_mode & 0o777 == 0o600
        assert len(Path(spawned.log_path).stem.split(".")[-1]) == 32
    finally:
        if spawned and isinstance(spawned, runner.Spawned) and spawned.child.poll() is None:
            spawned.child.kill()
            spawned.child.wait(timeout=5)
        conn.close()


# ---------------------------------------------------------------- the happy path


def test_queue_drains_and_reserved_ledger_is_clean(stack):
    stack.ok("type", "create", "t", "type=cpu,ram=64", "--", "sh", "-c", "echo {}; exit {}")
    r = stack.cli("task", "create", "t", "0", "1", "0")
    assert r.returncode == 1, r.stdout + r.stderr  # one failure
    assert r.stdout.strip().endswith("2 succeeded, 1 failed")
    assert "exit=1" in stack.status("--failure", "t")
    for line in stack.status("t").splitlines():
        assert stack.ok("task", "logs", line.split()[0]).startswith("sh -c ")
    ledger = subprocess.run([STATUS], cwd=stack.root, env=stack.env, capture_output=True, text=True).stdout
    assert ledger.count("backlogd") == 1 and "backlog:" not in ledger


def test_batches_share_a_log_and_resubmit_isolates_the_bad_input(stack):
    stack.ok("type", "create", "t", "-n", "2", "type=cpu,ram=16", "--", "sh", "-c", SH_BAD, "w", "{}")
    r = stack.cli("task", "create", "t", "a", "bad", "c")
    assert r.returncode == 2, r.stdout + r.stderr  # two failures
    assert stack.rows("t") == [("a", "failure"), ("bad", "failure"), ("c", "success")]
    ids = [l.split()[0] for l in stack.status("t").splitlines()]
    logs = [stack.ok("task", "logs", i) for i in ids]
    assert logs[0] == logs[1] and logs[0].startswith("sh -c ") and " w a bad\n" in logs[0]
    assert " w c\n" in logs[2]
    # resubmit without --batch: each runs alone and only the bad one fails
    stack.ok("task", "resubmit", "--failure", "t")
    assert wait_for(lambda: stack.rows("t") == [("a", "success"), ("bad", "failure"), ("c", "success")])
    assert len(stack.ok("task", "logs", "--all", ids[0]).split("==> ")) == 3  # two runs of a


def test_capacity_wait_then_admit(stack):
    stack.ok("type", "create", "slow", "type=cpu,ram=128", "--", "sh", "-c", "sleep 0.8; echo {}")
    stack.ok("task", "create", "--async", "slow", "one", "two", "three")
    assert wait_for(lambda: [s for _, s in stack.rows("slow")].count("in_progress") == 2)
    assert [s for _, s in stack.rows("slow")].count("pending") == 1  # 2 x 128 fills the 256 MiB device
    assert wait_for(lambda: [s for _, s in stack.rows("slow")] == ["success"] * 3, 10)
    assert "refused" not in stack.stderr().lower()


def test_priority_and_cwd_batching(stack):
    # Fill the device first so the three submissions are all queued before any of them can launch.
    stack.ok("type", "create", "block", "--priority", "1", "type=cpu,ram=256", "--", "sleep", "1.5")
    stack.ok("task", "create", "--async", "block", "x")
    assert wait_for(lambda: stack.rows("block") == [("x", "in_progress")])
    (stack.root / "a").mkdir()
    (stack.root / "b").mkdir()
    stack.ok("type", "create", "t", "-n", "10", "type=cpu,ram=16", "--", "echo", "{}")
    sub_env = dict(stack.env, BACKLOG_SOCKET="../b.sock")  # relative socket, one level down
    for cwd, args in (("a", ["a", "b"]), ("b", ["c"]), ("a", ["d"])):
        r = subprocess.run([BACKLOG, "task", "create", "--async", "t", *args], cwd=stack.root / cwd, env=sub_env,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    assert wait_for(lambda: all(s == "success" for _, s in stack.rows("t")))
    lines = [l for l in stack.stderr().splitlines() if l.startswith("echo ")]
    assert lines == ["echo a b d", "echo c"]


# ------------------------------------------------------------------ failures


def test_spawn_failures(stack):
    stack.ok("type", "create", "nf", "type=cpu,ram=16", "--", "/no/such/binary", "{}")
    stack.ok("type", "create", "np", "type=cpu,ram=16", "--", "/etc", "{}")  # a directory: PermissionError
    assert stack.cli("task", "create", "nf", "x").returncode == 1
    assert stack.cli("task", "create", "np", "y").returncode == 1
    assert "exit=127" in stack.status("nf") and "exit=126" in stack.status("np")
    (nf,) = stack.status("nf").splitlines()
    assert "command not found" in stack.ok("task", "logs", nf.split()[0])


def test_missing_cwd_fails_126(stack):
    stack.ok("type", "create", "block", "--priority", "1", "type=cpu,ram=256", "--", "sleep", "30")
    stack.ok("task", "create", "--async", "block", "x")  # the daemon now reacts to a submission at once; hold t back
    gone = stack.root / "gone"
    gone.mkdir()
    stack.ok("type", "create", "t", "type=cpu,ram=16", "--", "true")
    r = subprocess.run([BACKLOG, "task", "create", "--async", "t", "x"], cwd=gone, env=dict(stack.env, BACKLOG_SOCKET="../b.sock"),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    gone.rmdir()
    stack.ok("task", "cancel", "block")
    assert wait_for(lambda: "exit=126" in stack.status("t"))


def test_type_deleted_under_pending_task_fails_126(stack):
    stack.ok("type", "create", "block", "--priority", "1", "type=cpu,ram=256", "--", "sleep", "30")
    stack.ok("task", "create", "--async", "block", "x")  # keeps t's task pending
    stack.ok("type", "create", "t", "type=cpu,ram=16", "--", "true")
    stack.ok("task", "create", "--async", "t", "x")
    stack.bld.send_signal(signal.SIGTERM)
    assert stack.bld.wait(5) == 0
    stack.db("DELETE FROM types WHERE name = 't'")
    stack.start_backlogd()
    assert wait_for(lambda: stack.db_rows("t") == [("x", "failure")])
    assert "no longer exists" in stack.stderr()
    stack.ok("task", "cancel", "block")


# ---------------------------------------------------------------- cancelling


def test_cancel_running_batch_returns_mates_to_pending(stack):
    stack.ok("type", "create", "t", "-n", "2", "type=cpu,ram=16", "--", "sh", "-c", "sleep 30", "w", "{}")
    stack.ok("task", "create", "--async", "t", "a", "b")
    assert wait_for(lambda: stack.rows("t") == [("a", "in_progress"), ("b", "in_progress")])
    a_id = stack.status("t").splitlines()[0].split()[0]
    stack.ok("task", "cancel", a_id)
    assert wait_for(lambda: stack.rows("t")[0] == ("a", "cancelled"))
    assert stack.signal_of("a") == signal.SIGTERM
    # b went back to pending and now runs alone
    assert wait_for(lambda: stack.rows("t")[1] == ("b", "in_progress"))
    assert stack.cli("task", "logs", a_id).stdout.startswith("sh -c ")


def test_cancel_escalates_to_sigkill(stack):
    stack.ok("type", "create", "t", "type=cpu,ram=16", "--", "sh", "-c", "trap '' TERM; sleep 30")
    stack.ok("task", "create", "--async", "t", "x")
    assert wait_for(lambda: stack.rows("t") == [("x", "in_progress")])
    time.sleep(0.3)  # let sh install the trap
    stack.ok("task", "cancel", "t")
    assert wait_for(lambda: stack.rows("t") == [("x", "cancelled")], 5)
    assert stack.signal_of("x") == signal.SIGKILL


def test_cancel_pending_never_runs(stack):
    stack.ok("type", "create", "t", "type=cpu,ram=200", "--", "sleep", "30")  # only one fits at a time
    stack.ok("task", "create", "--async", "t", "a", "b")
    assert wait_for(lambda: stack.rows("t") == [("a", "in_progress"), ("b", "pending")])
    b_id = stack.status("t").splitlines()[1].split()[0]
    stack.ok("task", "cancel", b_id)
    assert stack.rows("t")[1] == ("b", "cancelled")
    stack.ok("task", "cancel", "t")
    assert wait_for(lambda: stack.rows("t") == [("a", "cancelled"), ("b", "cancelled")])
    assert "echo" not in stack.stderr() and stack.stderr().count("sleep 30") == 1


# ----------------------------------------------------------- stop and restart


def test_sigterm_kills_children_and_leaves_nothing_in_progress(stack):
    stack.ok("type", "create", "t", "type=cpu,ram=16", "--", "sleep", "30")
    stack.ok("task", "create", "--async", "t", "a")
    assert wait_for(lambda: stack.rows("t") == [("a", "in_progress")])
    stack.bld.send_signal(signal.SIGTERM)
    assert stack.bld.wait(timeout=10) == 0
    assert stack.db_rows("t") == [("a", "failure")] and stack.signal_of("a") == signal.SIGTERM
    assert "terminating 1 running" in stack.stderr()
    r = stack.cli("task", "status", "t")
    assert r.returncode == 3 and "backlogd is not running" in r.stderr
    ledger = subprocess.run([STATUS], cwd=stack.root, env=stack.env, capture_output=True, text=True).stdout
    assert "backlog" not in ledger


def test_reserved_death_is_fatal_and_restart_sweeps_orphans(stack):
    stack.ok("type", "create", "slow", "type=cpu,ram=16", "--", "sleep", "30")
    stack.ok("task", "create", "--async", "slow", "x")
    assert wait_for(lambda: stack.rows("slow") == [("x", "in_progress")])
    stack.rsv.kill()
    stack.rsv.wait()
    assert stack.bld.wait(timeout=10) == 1
    assert "reserved restarted" in stack.stderr()
    # The daemon terminated its child on the way out, so nothing is orphaned...
    assert stack.db_rows("slow") == [("x", "failure")]
    # ...but a crash would be. Fake one and check the startup sweep.
    stack.db("UPDATE tasks SET state='in_progress', pid=1")
    stack.start_reserved()
    stack.start_backlogd()
    assert wait_for(lambda: stack.rows("slow") == [("x", "failure")])
    assert "marked 1 orphaned task(s) failed" in stack.stderr()
    (x,) = stack.status("slow").splitlines()
    assert "orphaned by daemon restart" in stack.ok("task", "logs", x.split()[0])


def test_second_daemon_refuses_the_lock(stack):
    r = subprocess.run([BACKLOGD], cwd=stack.root, env=stack.env, capture_output=True, text=True)
    assert r.returncode == 1 and "another backlogd holds" in r.stderr


# --------------------------------------------------------------- environment


def test_venv_env(stack):
    venv = stack.root / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    stack.ok("type", "create", "--venv", str(venv), "t", "type=cpu,ram=16", "--", "sh", "-c", 'echo "$VIRTUAL_ENV|$PATH"')
    stack.ok("task", "create", "t", "x")
    (x,) = stack.status("t").splitlines()
    line = stack.ok("task", "logs", x.split()[0]).splitlines()[1]
    assert line.startswith(f"{venv}|{venv}/bin:")
