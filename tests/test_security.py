"""Jobs may only be launched as the user who submitted them."""

import os
import sys
from types import SimpleNamespace

import pytest

from backlog import daemon, db, runner
from backlog.machine import ReserveAndSpawn, SpawnFailed, Tick
from backlog.model import BySubmission, State
from tests.conftest import make_type


@pytest.mark.parametrize("owner,may_launch", [("self", True), ("foreign", False), ("unknown", False)])
def test_daemon_checks_submitted_uid_before_launch(conn, dbpath, monkeypatch, owner, may_launch):
    t = make_type()
    db.put_type(conn, t, False)
    uid = {"self": os.geteuid(), "foreign": os.geteuid() + 1, "unknown": -1}[owner]
    sid = db.create_submission(conn, t, "/", [["task"]], uid=uid)
    monkeypatch.setitem(sys.modules, "reserved", SimpleNamespace(sdk=SimpleNamespace(
        DaemonNotRunningError=RuntimeError, ReservationError=RuntimeError,
    )))
    launches = []

    def fake_launch(*args, **kwargs):
        launches.append(args)
        return runner.SpawnFailure(127, runner.spawn_log(dbpath, args[1][0], [], "test spawn failed"))

    monkeypatch.setattr(runner, "launch", fake_launch)
    shell = daemon.Shell(conn, dbpath)
    shell.step(Tick())

    assert bool(launches) is may_launch
    (task,) = db.tasks(conn, BySubmission(sid))
    assert task.state is State.FAILURE
    if not may_launch:
        assert task.exit_code == 126
        assert "submission uid does not match daemon uid" in open(task.log).read()


def test_launch_guard_checks_every_task_even_if_given_a_mixed_batch(conn, dbpath, monkeypatch):
    t = make_type(max_args=2)
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/", [["mine"]], uid=os.geteuid())
    sid = db.create_submission(conn, t, "/", [["theirs"]], uid=os.geteuid() + 1)
    (foreign,) = db.tasks(conn, BySubmission(sid))
    batch = (db.head(conn), foreign)
    monkeypatch.setitem(sys.modules, "reserved", SimpleNamespace(sdk=SimpleNamespace()))
    monkeypatch.setattr(runner, "launch", lambda *args, **kwargs: pytest.fail("launched mixed-uid batch"))
    (result,) = daemon.Shell(conn, dbpath).perform(ReserveAndSpawn(t, batch))
    assert isinstance(result, SpawnFailed) and result.exit_code == 126
