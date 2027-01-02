"""Live overview contract, durable attempt statistics and bounded socket reads."""

import io
import json
import socket
import threading
import time

import pytest

from backlog import cli, client, db, overview, protocol
from backlog.model import ByType, State
from backlog.tui.runtime import Poller, Received, Session
from backlog.tui.snapshot import Snapshot
from backlog.tui.source import LiveSource
from tests.conftest import make_type


def status(label="outside", identity="lease-1"):
    return {"devices": [
        {"name": "gpu:a", "metadata": {"type": "cuda"}, "capacity": {"ram": 100, "sms": 10}, "available": {"ram": 75, "sms": 8}},
        {"name": "gpu:b", "metadata": {"type": "cuda"}, "capacity": {"ram": 200, "sms": 20}, "available": {"ram": 150, "sms": 16}},
    ], "reservations": [{"id": identity, "label": label, "created_at": 1700000000,
        "allocations": [{"name": "gpu:a", "ram": 25, "sms": 2},
                        {"name": "gpu:b", "ram": 50, "sms": 4}]}]}


def window(conn, at="2026-12-24T01:02:00+00:00"):
    return db.overview_rows(conn, at)["windows"][0]


def test_history_counts_batches_retries_cancels_and_survives_clear_and_restart(conn, dbpath, monkeypatch):
    monkeypatch.setattr(db, "now", lambda: "2026-12-24T01:00:00+00:00")
    conn.execute("UPDATE meta SET value=:at WHERE key='history_started_at'", {"at": db.now()})
    t = make_type(max_args=2)
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/", [["a"], ["b"], ["c"], ["d"]])
    a, b, c, d = db.tasks(conn, ByType("t"))
    db.try_claim(conn, [a, b], 123, "/run1")
    db.finish(conn, [(a, State.FAILURE, 1, None), (b, State.FAILURE, 1, None)])
    db.finish(conn, [(a, State.FAILURE, 1, None)])  # duplicate notification
    monkeypatch.setattr(db, "now", lambda: "2026-12-24T01:01:00+00:00")
    db.resubmit_rows(conn, [db.get_task(conn, a.id)], batch=False)
    queued = db.overview_rows(conn, db.now())["queues"][0]
    assert queued["pending"] == 3
    assert queued["oldest_queued_at"] == "2026-12-24T01:00:00+00:00"
    db.try_claim(conn, [db.get_task(conn, a.id)], 124, "/run2")
    db.finish(conn, [(a, State.SUCCESS, 0, None)])
    db.cancel_rows(conn, [c])
    db.fail_pending(conn, [d], 127, None)
    expected = [{"recipe": "t", "success": 1, "failure": 3, "cancelled": 1}]
    assert window(conn)["outcomes"] == expected
    assert window(conn)["covered_seconds"] == 120
    db.clear(conn, ByType("t"), None)
    assert window(conn)["outcomes"] == expected
    reopened = db.open_db(dbpath)
    try:
        assert window(reopened)["outcomes"] == expected
    finally:
        reopened.close()


def test_requeue_resets_wait_and_orphan_outcomes_are_atomic(conn, monkeypatch):
    t = make_type()
    db.put_type(conn, t, False)
    monkeypatch.setattr(db, "now", lambda: "2026-12-24T01:00:00+00:00")
    db.create_submission(conn, t, "/", [["a"], ["b"]])
    a, b = db.tasks(conn, ByType("t"))
    db.try_claim(conn, [a, b], 1, "/run")
    monkeypatch.setattr(db, "now", lambda: "2026-12-24T01:01:00+00:00")
    db.finish(conn, [(a, State.PENDING, None, None)])
    assert db.overview_rows(conn, db.now())["queues"][0]["oldest_queued_at"] == db.now()
    db.sweep_orphans(conn)
    assert window(conn)["outcomes"][0]["failure"] == 1
    with pytest.raises(RuntimeError):
        with db.write(conn):
            conn.execute("UPDATE tasks SET state='failure', finished_at=:at WHERE id=:id", {"at": db.now(), "id": a.id})
            raise RuntimeError("rollback")
    assert window(conn)["outcomes"][0]["failure"] == 1


def test_v2_migration_marks_old_wait_unknown_and_starts_history_now(tmp_path):
    conn = db.connect(str(tmp_path/"old.db"))
    try:
        old = db.SCHEMA.replace("    queued_at        TEXT,\n", "").replace("    attempt          INTEGER NOT NULL DEFAULT 0,\n", "")
        conn.executescript(old)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '2')")
        t = make_type()
        db.put_type(conn, t, False)
        conn.execute("INSERT INTO submissions VALUES ('s','t','/',-1,'','2020-01-01T00:00:00+00:00')")
        conn.execute("""INSERT INTO tasks (id,submission,type,args,cwd,state,priority,submitted_at)
                        VALUES ('old','s','t','[]','/','pending',0,'2020-01-01T00:00:00+00:00')""")
        db.init(conn)
        result = db.overview_rows(conn, db.now())
        assert result["queues"][0]["oldest_queued_at"] is None
        assert result["windows"][0]["covered_seconds"] <= 1
        assert result["windows"][0]["outcomes"] == []
    finally:
        conn.close()


def test_overview_correlates_batch_and_multidevice_lease_and_preserves_external(conn):
    t = make_type(max_args=2)
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/", [["a"], ["b"], ["waiting"]])
    a, b, _ = db.tasks(conn, ByType("t"))
    db.try_claim(conn, [a, b], 123, "/run1")
    raw = status("backlog:"+a.id)
    raw["reservations"].extend(status()["reservations"])
    raw["reservations"][1]["id"] = "outside"
    data = overview.resources(raw, db.now())
    result = Snapshot.from_dict(overview.build(conn, data, lease_ids={123: "lease-1"}, commands={123: ["echo", "a", "b"]}))
    lease, external = result.reservations
    assert lease.task_ids == (a.id, b.id) and lease.pid == 123
    assert len(lease.allocations) == 2 and lease.command == ("echo", "a", "b")
    assert lease.work == "t: a, b" and lease.recipe == "t"
    assert external.recipe is None and external.run_id is None
    assert external.work == "outside"
    assert result.queues[0].runs == 1 and result.queues[0].pending == 1
    assert result.devices[0].budgets[0].unit == "MiB"
    # Cached old lease must not claim a new attempt with the same task ID.
    retry = Snapshot.from_dict(overview.build(conn, data, lease_ids={123: "new-lease"}))
    assert next(r for r in retry.reservations if r.id == "lease-1").run_id is None
    assert next(r for r in retry.reservations if r.id == "new-lease").task_ids == (a.id, b.id)
    assert "awaiting reserved sample" in retry.resources_error


def current(conn):
    return Snapshot.from_dict(overview.build(conn, {"devices": [], "reservations": [], "resources_at": None}))


def test_active_reservations_identify_each_batches_inputs(conn):
    t = make_type("csp", max_args=2)
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/", [["episode01.json"], ["episode 02.json"], ["episode03.json"]])
    a, b, c = db.tasks(conn, ByType("csp"))
    db.try_claim(conn, [a, b], 101, "/run1")
    db.try_claim(conn, [c], 102, "/run2")
    result = current(conn)  # also covers runs awaiting their first reserved sample
    runs = {r.pid: r for r in result.reservations}
    assert runs[101].work == "csp: episode01.json, 'episode 02.json'"
    assert runs[102].work == "csp: episode03.json"
    assert runs[101].task_ids == (a.id, b.id) and runs[102].task_ids == (c.id,)


def test_active_work_previews_are_bounded_and_handle_no_inputs(conn):
    t = make_type("csp")
    db.put_type(conn, t, False)
    db.create_submission(conn, t, "/", [["x"*6000], [], *[[f"episode{i}.json"] for i in range(db.INPUT_PREVIEW+1)]])
    large, empty, *batch = db.tasks(conn, ByType("csp"))
    db.try_claim(conn, [large], 101, "/large")
    db.try_claim(conn, [empty], 102, "/empty")
    db.try_claim(conn, batch, 103, "/batch")
    runs = {r.pid: r for r in current(conn).reservations}
    assert runs[101].work == "csp: "+"x"*512+"..."
    assert runs[102].work == "csp"
    assert runs[103].work.endswith("...") and f"episode{db.INPUT_PREVIEW}.json" not in runs[103].work


def test_up_next_matches_scheduler_priority_fifo_and_progress_groups(conn):
    low, high = make_type("low"), make_type("high", priority=10)
    for t in (low, high):
        db.put_type(conn, t, False)
    low_sid = db.create_submission(conn, low, "/low", [["old-low"], ["done-low"]])
    high_sid = db.create_submission(conn, high, "/high", [["first"], ["second"], ["third"], ["cancel"]])
    db.create_submission(conn, low, "/other", [["new-low"]])
    old, done = db.tasks(conn, ByType("low"))[:2]
    a, b, running, cancelled = db.tasks(conn, ByType("high"))
    db.try_claim(conn, [done], 1, "/done")
    db.finish(conn, [(done, State.FAILURE, 1, None)])
    db.try_claim(conn, [running], 2, "/running")
    db.cancel_rows(conn, [cancelled])
    result = current(conn)
    assert [t.id for t in result.upcoming] == [a.id, b.id, old.id, db.tasks(conn, ByType("low"))[-1].id]
    assert result.upcoming[0].id == db.head(conn).id
    assert result.upcoming[0].input == "first" and result.upcoming[0].cwd == "/high"
    recipes = {q.recipe: q for q in result.queues}
    assert (recipes["high"].progress.total, recipes["high"].progress.done, recipes["high"].pending) == (4, 1, 2)
    assert recipes["high"].progress.running_tasks == 1
    assert recipes["low"].progress.failure == 1
    submissions = {s.id: s for s in result.submissions}
    assert submissions[low_sid].progress.total == 2
    assert submissions[high_sid].progress.cancelled == 1
    # Input previews name what is going through: running first, then pending, then finished.
    assert (submissions[high_sid].inputs, submissions[high_sid].truncated) == ("third, first, second, cancel", False)
    assert submissions[low_sid].inputs == "old-low, done-low"
    assert recipes["high"].inputs == "third" and recipes["low"].inputs == ""
    # A resubmission reopens one task; the earlier failure remains in attempt metrics.
    db.resubmit_rows(conn, [db.get_task(conn, done.id)], batch=False)
    result = current(conn)
    assert next(q for q in result.queues if q.recipe == "low").progress.done == 0
    assert result.window(15).for_recipe("low").failure == 1
    db.cancel_rows(conn, [db.get_task(conn, old.id)])
    db.clear(conn, ByType("low"), [State.CANCELLED])
    assert next(q for q in current(conn).queues if q.recipe == "low").progress.total == 2


def test_queue_preview_is_bounded_and_large_inputs_are_marked_truncated(conn):
    t = make_type()
    db.put_type(conn, t, False)
    first = db.create_submission(conn, t, "/", [["x"*6000]])
    for i in range(db.OVERVIEW_LIMIT):
        db.create_submission(conn, t, "/", [[str(i)]])
    result = current(conn)
    assert result.queues[0].pending == db.OVERVIEW_LIMIT+1
    assert len(result.upcoming) == len(result.submissions) == db.OVERVIEW_LIMIT
    assert result.submission_count == db.OVERVIEW_LIMIT+1
    assert result.upcoming[0].submission == first
    assert result.upcoming[0].truncated and len(result.upcoming[0].input) <= 512
    wide = next(s for s in result.submissions if s.id == first)
    assert wide.truncated and len(wide.inputs) <= 512
    assert all(len(s.inputs) <= 512 for s in result.submissions)
    many = db.create_submission(conn, t, "/", [[f"file-{i}"] for i in range(db.INPUT_PREVIEW+4)])
    preview = next(s for s in current(conn).submissions if s.id == many)
    assert preview.inputs.split(", ") == [f"file-{i}" for i in range(db.INPUT_PREVIEW)] and preview.truncated


def test_sampler_keeps_last_good_data_and_never_blocks_overview(conn):
    entered, release = threading.Event(), threading.Event()
    def blocked(_):
        entered.set()
        release.wait(2)
        return status()
    sampler = overview.ResourceSampler(None, reader=blocked)
    sampler.start()
    try:
        assert entered.wait(1)
        result = Snapshot.from_dict(overview.build(conn, sampler.latest()))
        assert result.resources_at is None and result.resources_error
        release.set()
    finally:
        release.set()
        sampler.close()
    good = sampler.latest()
    assert good["resources_at"] is not None
    sampler.reader = lambda _: {"broken": True}
    sampler.sample()
    assert sampler.latest()["devices"] == good["devices"]
    assert sampler.latest()["resources_error"]


def test_real_overview_rpc_source_exports_and_recovers(served, conn):
    served.overview_provider = lambda: overview.build(conn, overview.resources(status(), db.now()))
    source = LiveSource("b.sock")
    snapshot = source.fetch()
    assert snapshot.reservations[0].id == "lease-1"
    session = Session()
    session.accept(Received(0, snapshot=snapshot))
    served.overview_provider = lambda: (_ for _ in ()).throw(ValueError("temporary outage"))
    with pytest.raises(ConnectionError, match="temporary outage"):
        source.fetch()
    session.accept(Received(1, error="temporary outage"))
    assert session.snapshot is snapshot
    served.overview_provider = lambda: overview.build(conn, overview.resources(status(identity="lease-2"), db.now()))
    assert source.fetch().reservations[0].id == "lease-2"
    out, err = io.StringIO(), io.StringIO()
    assert cli.main(["top", "--socket", "b.sock", "--format", "text"], out=out, err=err) == 0
    assert "lease-2" in out.getvalue() and not err.getvalue()
    source.close()


def test_large_partial_response_and_nonreading_peer_do_not_block_other_clients(served):
    served.overview_provider = lambda: {"padding": "x"*1_000_000}
    slow = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    slow.connect("b.sock")
    slow.sendall(protocol.request(1, "overview", [], {}))
    c = client.Client("b.sock", timeout=1)
    try:
        assert len(c.overview()["padding"]) == 1_000_000
        assert c.list_types() == []
    finally:
        c.close()
        slow.close()


def test_missing_daemon_exit_code_and_old_daemon_hint(tmp_path, monkeypatch, served):
    err = io.StringIO()
    assert cli.main(["top", "--socket", "missing.sock", "--format", "text"], out=io.StringIO(), err=err) == 3
    assert "not running" in err.getvalue()
    monkeypatch.setattr(client.Client, "overview", lambda _: (_ for _ in ()).throw(client.ServerError("unknown method 'overview'")), raising=False)
    with pytest.raises(ConnectionError, match="restart"):
        LiveSource("b.sock").fetch()


@pytest.mark.parametrize("kind", ["backlog", "reserved", "quit"])
def test_socket_deadline_and_quit_interrupts_inflight_read(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind("hang.sock")
    sock.listen()
    accepted, release = threading.Event(), threading.Event()
    def hang():
        c, _ = sock.accept()
        with c:
            c.recv(1024)
            accepted.set()
            release.wait(2)
    thread = threading.Thread(target=hang, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        if kind == "reserved":
            with pytest.raises(TimeoutError):
                overview.read_reserved("hang.sock", timeout=0.1)
            assert time.monotonic()-started < 1
        elif kind == "backlog":
            with pytest.raises(ConnectionError, match="timed out"):
                LiveSource("hang.sock", timeout=0.1).fetch()
            assert time.monotonic()-started < 1
        else:
            source = LiveSource("hang.sock", timeout=10)
            poller = Poller(source)
            poller.start()
            assert accepted.wait(1)
            poller.close()
            assert not poller.thread.is_alive()
            assert time.monotonic()-started < 1.5
    finally:
        release.set()
        thread.join(2)
        sock.close()
