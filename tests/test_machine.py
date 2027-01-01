"""The functional core. No sqlite, no processes, no reserved: events in, commands out."""

import itertools
import signal
from dataclasses import replace

import pytest

from backlog import machine as m
from backlog.machine import (
    Claim, ClaimFailed, Claimed, ChildExited, Exit, FailPending, Finish, Launched, Log, Machine, PendingFailed,
    Refused, ReserveAndSpawn, ReservedGone, Running, SentinelExpired, Signal, SpawnFailed, StopRequested, Tick, View,
    update,
)
from backlog.model import State, Task
from tests.conftest import make_type

_ids = itertools.count(1)
ME = 1000  # the daemon's uid; tasks and types default to it so only the policy tests say otherwise


def task(args=("x",), rowid=None, state=State.PENDING, cancel=False, solo=False, type="t", cwd="/", priority=0,
         uid=ME):
    n = next(_ids) if rowid is None else rowid
    return Task(
        rowid=n, id=f"{n:08x}-0000-0000-0000-000000000000", submission="s", type=type, args=list(args), cwd=cwd,
        state=state, priority=priority, exit_code=None, signal=None, pid=None, log=None, cancel_requested=cancel,
        solo=solo, submitted_at="", started_at=None, finished_at=None, uid=uid,
    )


def in_progress(t, cancel=False):
    return replace(t, state=State.IN_PROGRESS, cancel_requested=cancel)


def rows(*tasks):
    return {t.rowid: t for t in tasks}


def only(cmds, kind):
    found = [c for c in cmds if isinstance(c, kind)]
    assert len(found) == 1, cmds
    return found[0]


def no(cmds, kind):
    assert not [c for c in cmds if isinstance(c, kind)], cmds


T = make_type("t", script=("echo", "{}"), max_args=3, uid=ME)
GRACE = 10.0
S0 = Machine(kill_grace=GRACE, uid=ME)

# ------------------------------------------------------------------ launching


def test_tick_with_empty_queue_does_nothing():
    s, cmds = update(S0, View(), Tick(), 0.0)
    assert (s, cmds) == (S0, [])


def test_tick_launches_head_with_mates_up_to_max_args():
    h, a, b, c = task(["h"]), task(["a"]), task(["b"]), task(["c"])
    s, cmds = update(S0, View(head=h, head_type=T, mates=(a, b, c)), Tick(), 0.0)
    assert cmds == [ReserveAndSpawn(T, (h, a, b))]
    assert s.launching
    # Nothing else is attempted while the reservation is in flight.
    assert update(s, View(head=h, head_type=T, mates=(a, b, c)), Tick(), 1.0) == (s, [])


def test_fill_mode_takes_every_mate():
    t = make_type("t", script=("echo", "{}"), fill=True, uid=ME)
    h, mates = task(), tuple(task() for _ in range(20))
    _, cmds = update(S0, View(head=h, head_type=t, mates=mates), Tick(), 0.0)
    assert only(cmds, ReserveAndSpawn).batch == (h, *mates)


def test_launched_then_claimed_then_next_head():
    h, nxt = task(["h"]), task(["n"])
    s, _ = update(S0, View(head=h, head_type=T), Tick(), 0.0)
    s, cmds = update(s, View(head=h, head_type=T), Launched((h,), 100, "/log"), 0.0)
    assert cmds == [Claim((h,), 100, "/log")]
    assert not s.launching and s.running[100].tasks == (h,) and not s.running[100].claimed
    # After the claim the view no longer shows h at the head; the next head launches.
    s, cmds = update(s, View(head=nxt, head_type=T, rows=rows(in_progress(h))), Claimed(100), 0.0)
    assert s.running[100].claimed
    assert cmds == [ReserveAndSpawn(T, (nxt,))]


def test_refused_waits_for_tick_and_child_exit_retries():
    h = task()
    s, _ = update(S0, View(head=h, head_type=T), Tick(), 0.0)
    s, cmds = update(s, View(head=h, head_type=T), Refused((h,)), 0.0)
    assert cmds == [] and s.refused and not s.launching
    # A Claimed or PendingFailed does not retry while refused...
    assert update(s, View(head=h, head_type=T), PendingFailed(()), 0.0)[1] == []
    # ...but the next tick does.
    s, cmds = update(s, View(head=h, head_type=T), Tick(), 1.0)
    assert cmds == [ReserveAndSpawn(T, (h,))]


def test_child_exit_clears_refusal():
    h, other = task(), task()
    s = replace(S0, refused=True, running={5: Running((other,), 5, "/l", claimed=True)})
    s, cmds = update(s, View(head=h, head_type=T, rows=rows(in_progress(other))), ChildExited(5, 0), 0.0)
    assert [type(c) for c in cmds] == [Finish, ReserveAndSpawn]
    assert not s.refused and s.launching


def test_spawn_failure_marks_batch_failed_then_moves_on():
    h, a, nxt = task(), task(), task()
    s, _ = update(S0, View(head=h, head_type=T, mates=(a,)), Tick(), 0.0)
    s, cmds = update(s, View(head=h, head_type=T, mates=(a,)), SpawnFailed((h, a), 127, "/spawn.log"), 0.0)
    assert cmds[0] == FailPending((h, a), 127, log_path="/spawn.log")
    assert "exit 127" in only(cmds, Log).msg
    s, cmds = update(s, View(head=nxt, head_type=T), PendingFailed((h, a)), 0.0)
    assert cmds == [ReserveAndSpawn(T, (nxt,))]


def test_missing_type_fails_head_126():
    h = task()
    _, cmds = update(S0, View(head=h, head_type=None), Tick(), 0.0)
    fp = only(cmds, FailPending)
    assert (fp.batch, fp.exit_code, fp.log_path) == ((h,), 126, None) and "no longer exists" in fp.note
    no(cmds, ReserveAndSpawn)


def test_foreign_head_fails_126_and_the_queue_moves_on():
    h, nxt = task(uid=ME + 1), task()
    s, cmds = update(S0, View(head=h, head_type=T), Tick(), 0.0)
    fp = only(cmds, FailPending)
    assert (fp.batch, fp.exit_code) == ((h,), 126) and f"submitted by uid {ME + 1}" in fp.note
    no(cmds, ReserveAndSpawn)
    s, cmds = update(s, View(head=nxt, head_type=T), PendingFailed((h,)), 0.0)
    assert cmds == [ReserveAndSpawn(T, (nxt,))]


def test_foreign_type_fails_the_whole_batch_126():
    h, a = task(), task()
    theirs = replace(T, uid=ME + 1)
    _, cmds = update(S0, View(head=h, head_type=theirs, mates=(a,)), Tick(), 0.0)
    fp = only(cmds, FailPending)
    assert (fp.batch, fp.exit_code) == ((h, a), 126) and "owned by uid" in fp.note
    no(cmds, ReserveAndSpawn)


def test_a_foreign_mate_fails_the_batch_rather_than_running_it():
    h, a = task(), task(uid=-1)
    _, cmds = update(S0, View(head=h, head_type=T, mates=(a,)), Tick(), 0.0)
    assert only(cmds, FailPending).exit_code == 126 and f"task {a.id[:8]}" in only(cmds, FailPending).note
    no(cmds, ReserveAndSpawn)


def test_a_machine_without_a_uid_runs_nothing():
    h = task(uid=-1)
    _, cmds = update(Machine(kill_grace=GRACE), View(head=h, head_type=replace(T, uid=-1)), Tick(), 0.0)
    assert "no uid" in only(cmds, FailPending).note
    no(cmds, ReserveAndSpawn)


SMALL = replace(S0, arg_limit=40 * 1024)  # 20 KiB margin leaves 20 KiB for argv


def test_arg_max_alone_fails_head_126():
    h = task(["x" * 30_000])
    _, cmds = update(SMALL, View(head=h, head_type=T), Tick(), 0.0)
    assert only(cmds, FailPending).exit_code == 126
    assert "ARG_MAX" in only(cmds, FailPending).note


def test_arg_max_trims_batch():
    h = task(["x" * 8_000])
    mates = tuple(task(["y" * 8_000]) for _ in range(2))
    _, cmds = update(SMALL, View(head=h, head_type=T, mates=mates), Tick(), 0.0)
    assert len(only(cmds, ReserveAndSpawn).batch) == 2


# -------------------------------------------------------------------- reaping


def running(*tasks, pid=7, claimed=True, **kw):
    return replace(S0, running={pid: Running(tuple(tasks), pid, "/l", claimed=claimed, **kw)})


@pytest.mark.parametrize("status,expected", [
    (0, (State.SUCCESS, 0, None)),
    (7, (State.FAILURE, 7, None)),
    (-15, (State.FAILURE, None, 15)),
])
def test_exit_status_maps_to_outcome(status, expected):
    a, b = task(), task()
    s, cmds = update(running(a, b), View(rows=rows(in_progress(a), in_progress(b))), ChildExited(7, status), 0.0)
    fin = only(cmds, Finish)
    assert [(st, ec, sg) for _, st, ec, sg in fin.outcomes] == [expected, expected]
    assert s.running == {}


def test_cancelled_member_is_cancelled_and_mates_return_to_pending():
    a, b, c = task(), task(), task()
    view = View(rows=rows(in_progress(a), in_progress(b, cancel=True), in_progress(c)))
    _, cmds = update(running(a, b, c), view, ChildExited(7, -15), 0.0)
    assert [(t.rowid, st) for t, st, _, _ in only(cmds, Finish).outcomes] == [
        (a.rowid, State.PENDING), (b.rowid, State.CANCELLED), (c.rowid, State.PENDING),
    ]


def test_member_moved_under_us_is_skipped():
    a, b = task(), task()
    view = View(rows=rows(in_progress(a)))  # b was cleared
    _, cmds = update(running(a, b), view, ChildExited(7, 0), 0.0)
    assert [t.rowid for t, *_ in only(cmds, Finish).outcomes] == [a.rowid]


def test_unknown_child_is_ignored():
    assert update(S0, View(), ChildExited(999, 0), 0.0) == (S0, [])


def test_exit_before_claim_result_is_recorded_at_claim():
    """Event order the shell never produces, but the machine must survive it."""
    h = task()
    s, _ = update(S0, View(head=h, head_type=T), Launched((h,), 9, "/l"), 0.0)
    s, cmds = update(s, View(rows=rows(h)), ChildExited(9, 3), 0.0)
    assert cmds == [] and s.running[9].exit_status == 3
    s, cmds = update(s, View(rows=rows(in_progress(h))), Claimed(9), 0.0)
    assert only(cmds, Finish).outcomes[0][1:] == (State.FAILURE, 3, None)
    assert s.running == {}


def test_claim_failed_kills_child_and_moves_on():
    h, nxt = task(), task()
    s, _ = update(S0, View(head=h, head_type=T), Launched((h,), 9, "/l"), 0.0)
    s, cmds = update(s, View(head=nxt, head_type=T), ClaimFailed(9), 0.0)
    assert cmds == [Signal(9, signal.SIGKILL), ReserveAndSpawn(T, (nxt,))]
    assert 9 not in s.running
    # The later exit of that child is not ours to record.
    assert update(s, View(), ChildExited(9, -9), 0.0)[1] == []


def test_claim_failed_after_exit_does_not_signal():
    h = task()
    s, _ = update(S0, View(), Launched((h,), 9, "/l"), 0.0)
    s, _ = update(s, View(), ChildExited(9, 0), 0.0)
    _, cmds = update(s, View(), ClaimFailed(9), 0.0)
    no(cmds, Signal)


# --------------------------------------------------------------- cancelling


def test_cancel_sends_term_then_kill_after_grace():
    a = task()
    s = running(a)
    view = View(cancel_requested=frozenset({a.rowid}), rows=rows(in_progress(a, cancel=True)))
    s, cmds = update(s, view, Tick(), 100.0)
    assert cmds == [Signal(7, signal.SIGTERM)] and s.running[7].cancel_sent_at == 100.0
    assert update(s, view, Tick(), 100.0 + GRACE)[1] == []
    assert update(s, view, Tick(), 100.0 + GRACE + 0.1)[1] == [Signal(7, signal.SIGKILL)]


def test_cancel_only_targets_batches_containing_the_row():
    a, b = task(), task()
    s = replace(S0, running={1: Running((a,), 1, "/a", claimed=True), 2: Running((b,), 2, "/b", claimed=True)})
    view = View(cancel_requested=frozenset({b.rowid}), rows=rows(in_progress(a), in_progress(b, cancel=True)))
    _, cmds = update(s, view, Tick(), 0.0)
    assert cmds == [Signal(2, signal.SIGTERM)]


# ----------------------------------------------------------------- stopping


def test_stop_with_nothing_running_exits_zero():
    assert update(S0, View(), StopRequested(), 0.0)[1] == [Exit(0)]


def test_stop_terminates_running_escalates_and_exits_when_drained():
    a, b = task(), task()
    s = replace(S0, running={1: Running((a,), 1, "/a", claimed=True), 2: Running((b,), 2, "/b", claimed=True)})
    s, cmds = update(s, View(), StopRequested(), 50.0)
    assert s.stopping and s.stop_sent_at == 50.0
    assert [c for c in cmds if isinstance(c, Signal)] == [Signal(1, signal.SIGTERM), Signal(2, signal.SIGTERM)]
    # No launching while stopping, even with work pending.
    h = task()
    assert update(s, View(head=h, head_type=T), Tick(), 51.0)[1] == []
    assert update(s, View(), Tick(), 50.0 + GRACE + 1)[1] == [Signal(1, signal.SIGKILL), Signal(2, signal.SIGKILL)]
    s, cmds = update(s, View(rows=rows(in_progress(a))), ChildExited(1, -15), 61.0)
    assert only(cmds, Finish).outcomes[0][1] == State.FAILURE
    no(cmds, Exit)
    s, cmds = update(s, View(rows=rows(in_progress(b))), ChildExited(2, -9), 62.0)
    assert cmds[-1] == Exit(0)


def test_stop_is_idempotent():
    a = task()
    s, _ = update(running(a), View(), StopRequested(), 0.0)
    assert update(s, View(), StopRequested(), 1.0)[1] == []


@pytest.mark.parametrize("ev,text", [
    (ReservedGone("socket missing"), "unavailable"),
    (SentinelExpired("daemon restarted"), "restarted"),
])
def test_reserved_failure_is_fatal(ev, text):
    s, cmds = update(S0, View(), ev, 0.0)
    assert text in only(cmds, Log).msg and cmds[-1] == Exit(1) and s.fatal
    a = task()
    s, cmds = update(running(a), View(), ev, 0.0)
    assert Signal(7, signal.SIGTERM) in cmds and not any(isinstance(c, Exit) for c in cmds)
    _, cmds = update(s, View(rows=rows(in_progress(a))), ChildExited(7, -15), 1.0)
    assert cmds[-1] == Exit(1)


def test_gone_during_launch_clears_launching_and_keeps_pending():
    h = task()
    s, _ = update(S0, View(head=h, head_type=T), Tick(), 0.0)
    s, cmds = update(s, View(head=h, head_type=T), ReservedGone("x"), 0.0)
    assert not s.launching and cmds[-1] == Exit(1)
    no(cmds, FailPending)


def test_launched_after_stop_is_claimed_then_terminated():
    """Stop raced the reservation: the process exists, so its exit must be recorded."""
    h = task()
    s, _ = update(S0, View(head=h, head_type=T), Tick(), 0.0)
    s, _ = update(s, View(), StopRequested(), 5.0)
    s, cmds = update(s, View(), Launched((h,), 3, "/l"), 5.0)
    assert cmds == [Claim((h,), 3, "/l"), Signal(3, signal.SIGTERM)]
    s, cmds = update(s, View(rows=rows(in_progress(h))), Claimed(3), 5.0)
    assert cmds == []  # no launching while stopping
    _, cmds = update(s, View(rows=rows(in_progress(h))), ChildExited(3, -15), 6.0)
    assert cmds[-1] == Exit(0)


# ------------------------------------------------------- pure helpers alone


def test_mates_limit_is_one_batch():
    assert m.mates_limit(None, None) == 0
    assert m.mates_limit(task(), None) == 0
    assert m.mates_limit(task(solo=True), T) == 0
    assert m.mates_limit(task(), make_type("t", script=("echo", "{}"))) == 0  # -n 1: nothing to read
    assert m.mates_limit(task(), T) == 2  # max_args 3
    assert m.mates_limit(task(), make_type("t", script=("echo", "{}"), fill=True)) == -1


def test_select_batch_respects_solo_via_view():
    """The view carries no mates for a solo head; select_batch trusts it."""
    h = task(solo=True)
    assert m.select_batch(View(head=h, head_type=T), uid=ME) == (T, (h,))


def test_outcomes_helper_direct():
    a = task()
    r = Running((a,), 1, "/l", claimed=True)
    assert m.outcomes(r, rows(in_progress(a)), -9) == [(in_progress(a), State.FAILURE, None, 9)]
    assert m.outcomes(r, {}, 0) == []
