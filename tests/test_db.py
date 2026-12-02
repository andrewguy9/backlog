import os
import pytest

from backlog import db, daemon
from backlog.model import BySubmission, ByType, IllegalTransition, State, check_transition
from tests.conftest import make_type

UID = os.getuid()  # whose rows these tests create and read


def test_schema_and_version(conn):
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == str(db.SCHEMA_VERSION)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"types", "submissions", "tasks", "meta"} <= names


def test_transitions_table():
    legal = [(State.PENDING, State.IN_PROGRESS), (State.IN_PROGRESS, State.SUCCESS), (State.FAILURE, State.PENDING)]
    for a, b in legal:
        check_transition(a, b)
    for a, b in [(State.SUCCESS, State.PENDING), (State.PENDING, State.SUCCESS), (State.CANCELLED, State.SUCCESS)]:
        with pytest.raises(IllegalTransition):
            check_transition(a, b)


def test_put_type_and_replace_cascades_priority(conn):
    t = make_type("t", priority=1, uid=UID)
    assert db.put_type(conn, t, replace=False, uid=UID) is False
    with pytest.raises(db.DbError, match="exists"):
        db.put_type(conn, t, replace=False, uid=UID)
    sid = db.create_submission(conn, t, "/tmp", [["a"], ["b"]], uid=UID)
    assert all(x.priority == 1 for x in db.tasks(conn, BySubmission(sid), uid=UID))
    t2 = make_type("t", priority=5, uid=UID)
    assert db.put_type(conn, t2, replace=True, uid=UID) is True
    assert all(x.priority == 5 for x in db.tasks(conn, BySubmission(sid), uid=UID))


def test_identical_submissions_are_distinct(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=UID)
    s1 = db.create_submission(conn, t, "/tmp", [["a"]], uid=UID)
    s2 = db.create_submission(conn, t, "/tmp", [["a"]], uid=UID)
    assert s1 != s2
    assert len(db.tasks(conn, ByType("t"), uid=UID)) == 2


def test_resolve_id(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=UID)
    sid = db.create_submission(conn, t, "/tmp", [["a"], ["b"]], uid=UID)
    ids = [x.id for x in db.tasks(conn, ByType("t"), uid=UID)]
    assert db.resolve_id(conn, "tasks", ids[0][:8], uid=UID) == ids[0]
    assert db.resolve_id(conn, "tasks", ids[0], uid=UID) == ids[0]
    assert db.resolve_id(conn, "submissions", sid[:6], uid=UID) == sid
    with pytest.raises(db.DbError, match="too short"):
        db.resolve_id(conn, "tasks", "abc", uid=UID)
    with pytest.raises(db.DbError, match="no task matches"):
        db.resolve_id(conn, "tasks", "zzzz", uid=UID)
    # Force an ambiguity.
    conn.execute("UPDATE tasks SET id = 'aaaa-1' WHERE id = :id", {"id": ids[0]})
    conn.execute("UPDATE tasks SET id = 'aaaa-2' WHERE id = :id", {"id": ids[1]})
    with pytest.raises(db.DbError, match="ambiguous"):
        db.resolve_id(conn, "tasks", "aaaa", uid=UID)


def test_head_batch_and_claim(conn):
    t = make_type("t", max_args=3)
    db.put_type(conn, t, False, uid=UID)
    db.create_submission(conn, t, "/a", [["1"], ["2"], ["3"], ["4"]], uid=UID)
    db.create_submission(conn, t, "/b", [["5"]], uid=UID)
    head = db.head(conn, uid=UID)
    assert head.args == ["1"]
    mates = db.batch_mates(conn, head, 2, uid=UID)
    assert [m.args for m in mates] == [["2"], ["3"]]
    # cwd differs: never a batch-mate
    assert all(m.cwd == "/a" for m in db.batch_mates(conn, head, None, uid=UID))
    assert len(db.batch_mates(conn, head, None, uid=UID)) == 3
    batch = [head, *mates]
    assert db.try_claim(conn, batch, 123, "/log", uid=UID) is True
    assert db.head(conn, uid=UID).args == ["4"]
    # Second claim of the same rows fails and changes nothing.
    assert db.try_claim(conn, batch, 124, "/log2", uid=UID) is False
    claimed = db.tasks_by_rowid(conn, [x.rowid for x in batch], uid=UID)
    assert all(x.state == State.IN_PROGRESS and x.pid == 123 for x in claimed)


def test_batch_mates_share_an_owner_even_across_submissions(conn):
    t = make_type("t", max_args=4)
    db.put_type(conn, t, False, uid=101)
    db.create_submission(conn, t, "/a", [["head"]], uid=101)
    other = db.create_submission(conn, t, "/a", [["other"]], uid=101)
    conn.execute("UPDATE submissions SET uid=202 WHERE id=:id", {"id": other})
    conn.execute("UPDATE tasks SET uid=202 WHERE submission=:id", {"id": other})
    db.create_submission(conn, t, "/a", [["same"]], uid=101)
    head = db.head(conn, uid=101)
    assert head.uid == 101
    assert [task.args for task in db.batch_mates(conn, head, None, uid=101)] == [["same"]]


def test_types_have_owners_and_a_name_is_not_shared_between_them(conn):
    assert db.put_type(conn, make_type("t", uid=101), False, uid=101) is False
    assert db.get_type(conn, "t", uid=101).uid == 101
    assert db.get_type(conn, "t", uid=202) is None
    assert db.list_types(conn, uid=202) == [] and [x.name for x in db.list_types(conn, uid=101)] == ["t"]
    with pytest.raises(db.DbError, match="another user"):
        db.put_type(conn, make_type("t", uid=202), replace=True, uid=202)
    with pytest.raises(db.DbError, match="no type"):
        db.require_type(conn, "t", uid=202)
    # the owner's own replace still cascades priority, but only to the owner's pending rows
    db.create_submission(conn, make_type("t", uid=101), "/a", [["mine"]], uid=101)
    other = db.create_submission(conn, make_type("t", uid=101), "/a", [["theirs"]], uid=101)
    conn.execute("UPDATE submissions SET uid=202 WHERE id=:id", {"id": other})
    conn.execute("UPDATE tasks SET uid=202 WHERE submission=:id", {"id": other})
    db.put_type(conn, make_type("t", uid=101, priority=7), replace=True, uid=101)
    assert [x.priority for x in db.tasks(conn, ByType("t"), uid=101)] == [7]
    assert [x.priority for x in db.tasks(conn, ByType("t"), uid=202)] == [0]


def test_scoped_queries_see_and_touch_only_the_owners_rows(conn):
    t = make_type("t", uid=101)
    db.put_type(conn, t, False, uid=101)
    mine = db.create_submission(conn, t, "/a", [["m1"], ["m2"]], uid=101)
    theirs = db.create_submission(conn, t, "/a", [["t1"]], uid=101)
    conn.execute("UPDATE submissions SET uid=202 WHERE id=:id", {"id": theirs})
    conn.execute("UPDATE tasks SET uid=202 WHERE submission=:id", {"id": theirs})
    assert [x.args for x in db.tasks(conn, ByType("t"), uid=101)] == [["m1"], ["m2"]]
    assert db.tasks(conn, BySubmission(theirs), uid=101) == []
    assert db.get_submission(conn, theirs, uid=101) is None
    assert [r["id"] for r in db.list_submissions(conn, uid=101)] == [mine]
    with pytest.raises(db.DbError, match="no submission matches"):
        db.resolve_id(conn, "submissions", theirs[:8], uid=101)
    (foreign,) = db.tasks(conn, BySubmission(theirs), uid=202)
    assert db.get_task(conn, foreign.id, uid=101) is None
    assert db.task_ids(conn, BySubmission(theirs), uid=101) == []
    assert db.active_task_ids(conn, "t", uid=202) == [foreign.id]
    # a forged victim naming another owner's row changes nothing
    assert db.cancel_rows(conn, [foreign], uid=101) == ([], [])
    assert db.get_task(conn, foreign.id, uid=202).state == State.PENDING
    assert db.try_claim(conn, [foreign], 1, "/l", uid=101) is False
    assert db.try_claim(conn, [foreign], 1, "/l", uid=202) is True
    db.finish(conn, [(foreign, State.FAILURE, 1, None)], uid=202)
    with pytest.raises(db.DbError, match="changed state"):
        db.resubmit_rows(conn, [db.get_task(conn, foreign.id, uid=202)], batch=False, uid=101)
    assert db.get_task(conn, foreign.id, uid=202).state == State.FAILURE
    assert db.clear(conn, ByType("t"), [State.FAILURE], uid=101) == []  # the failed row is not mine
    assert db.get_task(conn, foreign.id, uid=202) is not None
    assert db.finished_tasks(conn, [foreign.id], uid=101) == []
    assert [x.id for x in db.finished_tasks(conn, [foreign.id], uid=202)] == [foreign.id]


def test_submission_requires_an_owned_type_and_uses_its_saved_priority(conn):
    db.put_type(conn, make_type("t", priority=3), False, uid=101)
    forged = make_type("t", priority=999, uid=202)
    with pytest.raises(db.DbError, match="no type"):
        db.create_submission(conn, forged, "/a", [["x"]], uid=202)
    assert db.list_submissions(conn, uid=202) == []
    sid = db.create_submission(conn, forged, "/a", [["x"]], uid=101)
    assert db.tasks(conn, BySubmission(sid), uid=101)[0].priority == 3


def test_daemon_reads_and_mutations_leave_foreign_jobs_alone(conn, tmp_path, monkeypatch):
    db.put_type(conn, make_type("mine", priority=1), False, uid=101)
    db.put_type(conn, make_type("theirs", priority=10), False, uid=202)
    mine = db.create_submission(conn, make_type("mine"), "/a", [["active"], ["pending"]], uid=101)
    theirs = db.create_submission(conn, make_type("theirs"), "/a", [["active"], ["pending"]], uid=202)
    my_active, my_pending = db.tasks(conn, BySubmission(mine), uid=101)
    their_active, their_pending = db.tasks(conn, BySubmission(theirs), uid=202)
    assert db.try_claim(conn, [my_active], 1, "/mine.log", uid=101)
    assert db.try_claim(conn, [their_active], 2, "/theirs.log", uid=202)

    monkeypatch.setattr(daemon.policy, "daemon_uid", lambda: 101)
    shell = daemon.Shell(conn, str(tmp_path / "backlog.db"))
    view = shell.view()
    assert view.head.id == my_pending.id
    assert view.head_type.name == "mine"
    assert db.head(conn, uid=202).id == their_pending.id
    assert db.head_type(conn, their_pending, uid=101) is None
    assert db.batch_mates(conn, their_pending, None, uid=101) == []
    assert db.tasks_by_rowid(conn, [my_active.rowid, their_active.rowid], uid=101)[0].id == my_active.id
    assert len(db.tasks_by_rowid(conn, [my_active.rowid, their_active.rowid], uid=101)) == 1
    assert db.try_claim(conn, [their_pending], 3, "/wrong.log", uid=101) is False
    db.fail_pending(conn, [their_pending], 126, None, uid=101)
    db.finish(conn, [(their_active, State.SUCCESS, 0, None)], uid=101)
    assert db.get_task(conn, their_pending.id, uid=202).state == State.PENDING
    assert db.get_task(conn, their_active.id, uid=202).state == State.IN_PROGRESS

    shell.sweep()
    assert db.get_task(conn, my_active.id, uid=101).state == State.FAILURE
    assert db.get_task(conn, their_active.id, uid=202).state == State.IN_PROGRESS
    assert db.get_task(conn, their_pending.id, uid=202).state == State.PENDING
    assert db.cancel_requested_rowids(conn, uid=101) == set()
    assert db.logs_in_use(conn, ["/theirs.log"], uid=101) == set()
    assert db.logs_in_use(conn, ["/theirs.log"], uid=202) == {"/theirs.log"}


def test_priority_and_solo_rules(conn):
    hi = make_type("hi", priority=10, max_args=5)
    lo = make_type("lo", priority=0)
    db.put_type(conn, hi, False, uid=UID)
    db.put_type(conn, lo, False, uid=UID)
    db.create_submission(conn, lo, "/a", [["low"]], uid=UID)
    sid = db.create_submission(conn, hi, "/a", [["h1"], ["h2"]], uid=UID)
    assert db.head(conn, uid=UID).args == ["h1"]
    # A pending task whose priority was lowered is not swept into the batch.
    conn.execute("UPDATE tasks SET priority=0 WHERE args='[\"h2\"]'")
    assert db.batch_mates(conn, db.head(conn, uid=UID), None, uid=UID) == []
    conn.execute("UPDATE tasks SET priority=10, solo=1 WHERE args='[\"h2\"]'")
    assert db.batch_mates(conn, db.head(conn, uid=UID), None, uid=UID) == []
    conn.execute("UPDATE tasks SET solo=1 WHERE args='[\"h1\"]'")
    assert db.batch_mates(conn, db.head(conn, uid=UID), None, uid=UID) == []


def test_finish_cancel_resubmit_clear(conn):
    t = make_type("t", max_args=2)
    db.put_type(conn, t, False, uid=UID)
    sid = db.create_submission(conn, t, "/a", [["1"], ["2"], ["3"]], uid=UID)
    a, b, c = db.tasks(conn, ByType("t"), uid=UID)
    db.try_claim(conn, [a, b], 1, "/log", uid=UID)
    db.finish(conn, [(a, State.SUCCESS, 0, None), (b, State.FAILURE, 1, None)], uid=UID)
    a, b, c = db.tasks(conn, ByType("t"), uid=UID)
    assert (a.state, a.exit_code) == (State.SUCCESS, 0)
    assert (b.state, b.exit_code) == (State.FAILURE, 1)
    # cancel: pending -> cancelled; in_progress -> cancel_requested
    db.try_claim(conn, [c], 2, "/log2", uid=UID)
    cancelled, requested = db.cancel(conn, ByType("t"), None, uid=UID)
    assert [x.id for x in requested] == [c.id]
    assert cancelled == []
    assert db.cancel_requested_rowids(conn, uid=UID) == {c.rowid}
    db.finish(conn, [(c, State.CANCELLED, None, 15)], uid=UID)
    # resubmit failed + cancelled -> pending solo
    victims = db.resubmit(conn, BySubmission(sid), None, batch=False, uid=UID)
    assert {x.id for x in victims} == {b.id, c.id}
    pend = db.tasks(conn, ByType("t"), [State.PENDING], uid=UID)
    assert all(x.solo and x.exit_code is None and x.finished_at is None for x in pend)
    # clear: success only; submission survives
    gone = db.clear(conn, ByType("t"), [State.SUCCESS], uid=UID)
    assert [x.id for x in gone] == [a.id]
    assert db.get_submission(conn, sid, uid=UID) is not None
    db.clear(conn, ByType("t"), None, uid=UID)
    assert db.get_submission(conn, sid, uid=UID) is None
    assert db.list_submissions(conn, uid=UID) == []


def test_clear_never_touches_in_progress(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=UID)
    db.create_submission(conn, t, "/a", [["1"]], uid=UID)
    (a,) = db.tasks(conn, ByType("t"), uid=UID)
    db.try_claim(conn, [a], 1, "/log", uid=UID)
    assert db.clear(conn, ByType("t"), None, uid=UID) == []
    assert db.tasks(conn, ByType("t"), uid=UID)[0].state == State.IN_PROGRESS


def test_sweep_orphans(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=UID)
    db.create_submission(conn, t, "/a", [["1"], ["2"]], uid=UID)
    a, b = db.tasks(conn, ByType("t"), uid=UID)
    db.try_claim(conn, [a], 1, "/log", uid=UID)
    orphans = db.sweep_orphans(conn, uid=UID)
    assert [x.id for x in orphans] == [a.id]
    a2 = db.get_task(conn, a.id, uid=UID)
    assert a2.state == State.FAILURE and a2.exit_code is None and a2.pid is None


def test_list_submissions_counts(conn):
    t = make_type()
    db.put_type(conn, t, False, uid=UID)
    s1 = db.create_submission(conn, t, "/a", [["1"], ["2"], ["3"]], uid=UID)
    a, b, c = db.tasks(conn, BySubmission(s1), uid=UID)
    db.try_claim(conn, [a, b], 1, "/l", uid=UID)
    db.finish(conn, [(a, State.SUCCESS, 0, None), (b, State.FAILURE, 2, None)], uid=UID)
    (row,) = db.list_submissions(conn, uid=UID)
    assert (row["total"], row["done"], row["failed"]) == (3, 2, 1)
