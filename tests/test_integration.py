"""Against a real reserved daemon (cpu-only config). Marked slow."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.slow

BIN = os.path.dirname(sys.executable)
RESERVED = os.path.join(BIN, "reserved")
BACKLOGD = os.path.join(BIN, "backlogd")
BACKLOG = os.path.join(BIN, "backlog")


def _wait(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def stack(tmp_path):
    if not (os.path.exists(RESERVED) and os.path.exists(BACKLOGD)):
        pytest.skip("reserved/backlogd not installed in this interpreter's bin")
    # AF_UNIX paths are short; run everything from tmp_path with a relative socket.
    (tmp_path / "cpu.json").write_text(json.dumps({"devices": [{"name": "cpu", "type": "cpu", "ram_mb": 256, "compute_units": 4}]}))
    env = dict(os.environ, BACKLOG_HOME=str(tmp_path / "home"), RESERVED_SOCKET="./r.sock")
    rsv = subprocess.Popen([RESERVED, "--config", "cpu.json", "--socket", "./r.sock"], cwd=tmp_path, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert _wait(lambda: (tmp_path / "r.sock").exists())
    bld = subprocess.Popen([BACKLOGD, "--poll", "0.1"], cwd=tmp_path, env=env, stderr=subprocess.PIPE, text=True)
    time.sleep(0.5)
    assert bld.poll() is None, bld.stderr.read()

    def cli(*args, **kw):
        return subprocess.run([BACKLOG, *args], cwd=tmp_path, env=env, capture_output=True, text=True, **kw)

    yield tmp_path, env, rsv, bld, cli
    for p in (bld, rsv):
        if p.poll() is None:
            p.kill()
            p.wait()


def test_queue_drains_and_status_is_clean(stack):
    tmp_path, env, rsv, bld, cli = stack
    r = cli("type", "create", "t", "type=cpu,ram=64", "--", "sh", "-c", 'echo {}; exit {}')
    assert r.returncode == 0, r.stderr
    r = cli("task", "create", "t", "0", "1", "0")
    assert r.returncode == 1, r.stdout + r.stderr  # one failure
    assert r.stdout.strip().endswith("2 succeeded, 1 failed")
    st = cli("task", "status", "--failure", "t").stdout
    assert "exit=1" in st
    for tid in [l.split()[0] for l in cli("task", "status", "t").stdout.splitlines()]:
        log = cli("task", "logs", tid).stdout
        assert log.startswith("sh -c ")
    status = subprocess.run([os.path.join(BIN, "reserve-status")], cwd=tmp_path, env=env, capture_output=True, text=True).stdout
    assert status.count("backlogd") == 1 and "backlog:" not in status
    bld.send_signal(signal.SIGTERM)
    assert bld.wait(timeout=10) == 0
    assert cli("task", "status", "--in-progress", "t").stdout == ""


def test_reserved_restart_is_fatal_and_sweep_marks_failed(stack):
    tmp_path, env, rsv, bld, cli = stack
    cli("type", "create", "slow", "type=cpu,ram=64", "--", "sleep", "30")
    cli("task", "create", "--async", "slow", "x")
    assert _wait(lambda: "in_progress" in cli("task", "status", "slow").stdout)
    rsv.kill()
    rsv.wait()
    assert bld.wait(timeout=10) == 1
    # Children were killed by the daemon's shutdown; nothing stays in_progress.
    assert cli("task", "status", "--in-progress", "slow").stdout == ""
    assert "failure" in cli("task", "status", "slow").stdout
