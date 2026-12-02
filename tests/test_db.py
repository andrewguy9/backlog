import os
import pytest

from backlog import db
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
    assert db.put_type(conn, t, replace=False) is False
    with pytest.raises(db.DbError, match="exists"):
        db.put_type(conn, t, replace=False)
    sid = db.create_submission(conn, t, "/tmp", [["a"], ["b"]], uid=UID)
    assert all(x.priority == 1 for x in db.tasks(conn, BySubmission(sid), uid=UID))
    t2 = make_type("t", priority=5, uid=UID)
    assert db.put_type(conn, t2, replace=True) is True
    assert all(x.priority == 5 for x in db.tasks(conn, BySubmission(sid), uid=UID))


def test_identical_submissions_are_distinct(conn):
    t = make_type()
    db.put_type(conn, t, False)
    s1 = db.create_submission(conn, t, "/tmp", [["a"]], uid=UID)
    s2 = db.create_submission(conn, t, "/tmp", [["a"]], uid=UID)
    assert s1 != s2
    assert len(db.tasks(conn, ByType("t"), uid=UID)) == 2


def test_resolve_id(conn):
    t = make_type()
    db.put_type(conn, t, False)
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
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/a", [["1"], ["2"], ["3"], ["4"]], uid=UID)
    db.create_submission(conn, t, "/b", [["5"]], uid=UID)
    head = db.head(conn)
    assert head.args == ["1"]
    mates = db.batch_mates(conn, head, 2)
    assert [m.args for m in mates] == [["2"], ["3"]]
    # cwd differs: never a batch-mate
    assert all(m.cwd == "/a" for m in db.batch_mates(conn, head, None))
    assert len(db.batch_mates(conn, head, None)) == 3
    batch = [head, *mates]
    assert db.try_claim(conn, batch, 123, "/log") is True
    assert db.head(conn).args == ["4"]
    # Second claim of the same rows fails and changes nothing.
    assert db.try_claim(conn, batch, 124, "/log2") is False
    claimed = db.tasks_by_rowid(conn, [x.rowid for x in batch])
    assert all(x.state == State.IN_PROGRESS and x.pid == 123 for x in claimed)


def test_batch_mates_share_an_owner_even_across_submissions(conn):
    t = make_type("t", max_args=4)
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/a", [["head"]], uid=101)
    db.create_submission(conn, t, "/a", [["other"]], uid=202)
    db.create_submission(conn, t, "/a", [["same"]], uid=101)
    head = db.head(conn)
    assert head.uid == 101
    assert [task.args for task in db.batch_mates(conn, head, None)] == [["same"]]


def test_types_have_owners_and_a_name_is_not_shared_between_them(conn):
    assert db.put_type(conn, make_type("t", uid=101), False) is False
    assert db.get_type(conn, "t", uid=101).uid == 101
    assert db.get_type(conn, "t", uid=202) is None
    assert db.list_types(conn, uid=202) == [] and [x.name for x in db.list_types(conn, uid=101)] == ["t"]
    with pytest.raises(db.DbError, match="another user"):
        db.put_type(conn, make_type("t", uid=202), replace=True)
    with pytest.raises(db.DbError, match="no type"):
        db.require_type(conn, "t", uid=202)
    # the owner's own replace still cascades priority, but only to the owner's pending rows
    db.create_submission(conn, make_type("t", uid=101), "/a", [["mine"]], uid=101)
    db.create_submission(conn, make_type("t", uid=101), "/a", [["theirs"]], uid=202)
    db.put_type(conn, make_type("t", uid=101, priority=7), replace=True)
    assert [x.priority for x in db.tasks(conn, ByType("t"), uid=101)] == [7]
    assert [x.priority for x in db.tasks(conn, ByType("t"), uid=202)] == [0]


def test_scoped_queries_see_and_touch_only_the_owners_rows(conn):
    t = make_type("t", uid=101)
    db.put_type(conn, t, False)
    mine = db.create_submission(conn, t, "/a", [["m1"], ["m2"]], uid=101)
    theirs = db.create_submission(conn, t, "/a", [["t1"]], uid=202)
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
    db.try_claim(conn, [foreign], 1, "/l")
    db.finish(conn, [(foreign, State.FAILURE, 1, None)])
    with pytest.raises(db.DbError, match="changed state"):
        db.resubmit_rows(conn, [db.get_task(conn, foreign.id, uid=202)], batch=False, uid=101)
    assert db.get_task(conn, foreign.id, uid=202).state == State.FAILURE
    assert db.clear(conn, ByType("t"), [State.FAILURE], uid=101) == []  # the failed row is not mine
    assert db.get_task(conn, foreign.id, uid=202) is not None
    assert db.finished_tasks(conn, [foreign.id], uid=101) == []
    assert [x.id for x in db.finished_tasks(conn, [foreign.id], uid=202)] == [foreign.id]


def test_priority_and_solo_rules(conn):
    hi = make_type("hi", priority=10, max_args=5)
    lo = make_type("lo", priority=0)
    db.put_type(conn, hi, False)
    db.put_type(conn, lo, False)
    db.create_submission(conn, lo, "/a", [["low"]], uid=UID)
    sid = db.create_submission(conn, hi, "/a", [["h1"], ["h2"]], uid=UID)
    assert db.head(conn).args == ["h1"]
    # A pending task whose priority was lowered is not swept into the batch.
    conn.execute("UPDATE tasks SET priority=0 WHERE args='[\"h2\"]'")
    assert db.batch_mates(conn, db.head(conn), None) == []
    conn.execute("UPDATE tasks SET priority=10, solo=1 WHERE args='[\"h2\"]'")
    assert db.batch_mates(conn, db.head(conn), None) == []
    conn.execute("UPDATE tasks SET solo=1 WHERE args='[\"h1\"]'")
    assert db.batch_mates(conn, db.head(conn), None) == []


def test_finish_cancel_resubmit_clear(conn):
    t = make_type("t", max_args=2)
    db.put_type(conn, t, False)
    sid = db.create_submission(conn, t, "/a", [["1"], ["2"], ["3"]], uid=UID)
    a, b, c = db.tasks(conn, ByType("t"), uid=UID)
    db.try_claim(conn, [a, b], 1, "/log")
    db.finish(conn, [(a, State.SUCCESS, 0, None), (b, State.FAILURE, 1, None)])
    a, b, c = db.tasks(conn, ByType("t"), uid=UID)
    assert (a.state, a.exit_code) == (State.SUCCESS, 0)
    assert (b.state, b.exit_code) == (State.FAILURE, 1)
    # cancel: pending -> cancelled; in_progress -> cancel_requested
    db.try_claim(conn, [c], 2, "/log2")
    cancelled, requested = db.cancel(conn, ByType("t"), None, uid=UID)
    assert [x.id for x in requested] == [c.id]
    assert cancelled == []
    assert db.cancel_requested_rowids(conn) == {c.rowid}
    db.finish(conn, [(c, State.CANCELLED, None, 15)])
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
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/a", [["1"]], uid=UID)
    (a,) = db.tasks(conn, ByType("t"), uid=UID)
    db.try_claim(conn, [a], 1, "/log")
    assert db.clear(conn, ByType("t"), None, uid=UID) == []
    assert db.tasks(conn, ByType("t"), uid=UID)[0].state == State.IN_PROGRESS


def test_sweep_orphans(conn):
    t = make_type()
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/a", [["1"], ["2"]], uid=UID)
    a, b = db.tasks(conn, ByType("t"), uid=UID)
    db.try_claim(conn, [a], 1, "/log")
    orphans = db.sweep_orphans(conn)
    assert [x.id for x in orphans] == [a.id]
    a2 = db.get_task(conn, a.id, uid=UID)
    assert a2.state == State.FAILURE and a2.exit_code is None and a2.pid is None


def test_list_submissions_counts(conn):
    t = make_type()
    db.put_type(conn, t, False)
    s1 = db.create_submission(conn, t, "/a", [["1"], ["2"], ["3"]], uid=UID)
    a, b, c = db.tasks(conn, BySubmission(s1), uid=UID)
    db.try_claim(conn, [a, b], 1, "/l")
    db.finish(conn, [(a, State.SUCCESS, 0, None), (b, State.FAILURE, 2, None)])
    (row,) = db.list_submissions(conn, uid=UID)
    assert (row["total"], row["done"], row["failed"]) == (3, 2, 1)
