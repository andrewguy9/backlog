"""The daemon's functional core (PLAN section 7).

``update(state, view, event, now)`` is a pure function from the current
machine state, a snapshot of the database, and one event to the next state
and a list of commands. Nothing here imports sqlite, subprocess, signal, or
reserved. The imperative shell in ``daemon.py`` turns OS triggers into events,
reads the view, performs the commands, and feeds any results back as events.
"""

from __future__ import annotations

import signal as _signal
from dataclasses import dataclass, field, replace
from typing import Mapping, Union

from backlog import policy, script
from backlog.model import State as TaskState
from backlog.model import Task, Type

SIGTERM = int(_signal.SIGTERM)
SIGKILL = int(_signal.SIGKILL)

Batch = tuple[Task, ...]

# ------------------------------------------------------------------ events


@dataclass(frozen=True)
class Tick:
    """The timer fired. The shell also sends one after waking for any reason."""


@dataclass(frozen=True)
class ChildExited:
    pid: int
    status: int  # Popen.returncode: >= 0 exit code, < 0 negated signal


@dataclass(frozen=True)
class Launched:
    """ReserveAndSpawn produced a process. Not yet claimed in the database."""

    batch: Batch
    pid: int
    log_path: str


@dataclass(frozen=True)
class Refused:
    """reserved had no room. Try again on the next tick or child exit."""

    batch: Batch


@dataclass(frozen=True)
class SpawnFailed:
    """The reservation was granted but no process came of it (126/127)."""

    batch: Batch
    exit_code: int
    log_path: str


@dataclass(frozen=True)
class ReservedGone:
    reason: str


@dataclass(frozen=True)
class SentinelExpired:
    reason: str


@dataclass(frozen=True)
class Claimed:
    pid: int


@dataclass(frozen=True)
class ClaimFailed:
    """A CLI clear or cancel moved a row between select and claim."""

    pid: int


@dataclass(frozen=True)
class PendingFailed:
    """A FailPending command was written."""

    batch: Batch


@dataclass(frozen=True)
class StopRequested:
    """SIGTERM or SIGINT."""


Event = Union[
    Tick, ChildExited, Launched, Refused, SpawnFailed, ReservedGone, SentinelExpired,
    Claimed, ClaimFailed, PendingFailed, StopRequested,
]

# ---------------------------------------------------------------- commands


@dataclass(frozen=True)
class ReserveAndSpawn:
    type: Type
    batch: Batch


@dataclass(frozen=True)
class Signal:
    pid: int
    sig: int


@dataclass(frozen=True)
class Claim:
    batch: Batch
    pid: int
    log_path: str


@dataclass(frozen=True)
class Finish:
    outcomes: tuple[tuple[Task, TaskState, int | None, int | None], ...]


@dataclass(frozen=True)
class FailPending:
    """pending -> failure without a process. ``log_path`` when the shell already
    wrote a log; otherwise ``note`` is what it should write."""

    batch: Batch
    exit_code: int
    log_path: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class Log:
    msg: str


@dataclass(frozen=True)
class Exit:
    code: int


Command = Union[ReserveAndSpawn, Signal, Claim, Finish, FailPending, Log, Exit]

# -------------------------------------------------------------------- view


@dataclass(frozen=True)
class View:
    """What the shell reads from the database before each update."""

    head: Task | None = None
    head_type: Type | None = None
    mates: Batch = ()  # pending rows that may share the head's invocation, rowid order, mates_limit() of them
    cancel_requested: frozenset[int] = frozenset()  # rowids of in_progress rows with a cancel pending
    rows: Mapping[int, Task] = field(default_factory=dict)  # current rows of every running batch member


# ------------------------------------------------------------------- state


@dataclass(frozen=True)
class Running:
    tasks: Batch
    pid: int
    log_path: str
    claimed: bool = False
    cancel_sent_at: float | None = None
    exit_status: int | None = None  # exited before the claim result arrived


@dataclass(frozen=True)
class Machine:
    running: Mapping[int, Running] = field(default_factory=dict)
    launching: bool = False  # a ReserveAndSpawn is outstanding
    refused: bool = False  # wait for a tick or a child exit before trying again
    stopping: bool = False
    fatal: str | None = None
    stop_sent_at: float | None = None
    kill_grace: float = 10.0
    # ARG_MAX accounting: the environment the children will get and the limit
    # to fit under (None: the OS value). The shell fills these in at startup.
    env: Mapping[str, str] = field(default_factory=dict)
    arg_limit: int | None = None
    # Who the daemon is, and so who every task runs as. The shell fills this in
    # at startup from policy.daemon_uid(); until then nothing is allowed to run.
    uid: int = -1


Result = tuple[Machine, list[Command]]

# ----------------------------------------------------------- pure helpers


def outcomes(r: Running, rows: Mapping[int, Task], status: int) -> list[tuple[Task, TaskState, int | None, int | None]]:
    """New state for each member of a reaped batch (PLAN 7.6)."""
    exit_code, sig = (status, None) if status >= 0 else (None, -status)
    current = [rows[t.rowid] for t in r.tasks if t.rowid in rows]
    any_cancel = any(t.cancel_requested for t in current)
    out = []
    for cur in current:
        if cur.state != TaskState.IN_PROGRESS:
            continue  # cleared or otherwise moved under us
        if cur.cancel_requested:
            st = TaskState.CANCELLED
        elif any_cancel:
            st = TaskState.PENDING
        else:
            st = TaskState.SUCCESS if status == 0 else TaskState.FAILURE
        out.append((cur, st, exit_code, sig))
    return out


def mates_limit(head: Task | None, t: Type | None) -> int:
    """How many batch-mates the view needs to carry for this head: one batch's
    worth. 0 for a solo head or a type that does not batch; -1 (no limit) in
    fill mode, where ARG_MAX is the only bound."""
    if head is None or t is None or head.solo:
        return 0
    per = t.tasks_per_invocation()
    return -1 if per is None else per - 1


def select_batch(
    view: View, env: Mapping[str, str] = {}, arg_limit: int | None = None, uid: int = -1,
) -> tuple[Type, Batch] | FailPending | None:
    """What to launch next, or why the head cannot run (PLAN 6.4, 7.4).
    The single-user policy is applied here: a batch runs only if its type and
    every task in it belong to `uid`, the daemon's own identity."""
    head, t = view.head, view.head_type
    if head is None:
        return None
    if t is None:
        return FailPending((head,), 126, note=f"type {head.type!r} no longer exists")
    parsed = script.parse_script(t.script)
    per = t.tasks_per_invocation()
    mates = view.mates if per is None else view.mates[: per - 1]
    batch = (head, *mates)
    refusal = policy.launch_refusal(batch, t, uid)
    if refusal:
        return FailPending(batch, 126, note=refusal)
    if not script.fits(parsed, [head.args], dict(env), arg_limit):
        return FailPending((head,), 126, note="arguments exceed ARG_MAX even alone")
    n = script.fit_batch(parsed, [x.args for x in batch], dict(env), arg_limit)
    return t, batch[:n]


def _without(m: Mapping[int, Running], pid: int) -> dict[int, Running]:
    return {k: v for k, v in m.items() if k != pid}


def _with(m: Mapping[int, Running], r: Running) -> dict[int, Running]:
    return {**m, r.pid: r}


def _maybe_launch(s: Machine, view: View) -> Result:
    if s.stopping or s.launching or s.refused:
        return s, []
    choice = select_batch(view, s.env, s.arg_limit, s.uid)
    if choice is None:
        return s, []
    if isinstance(choice, FailPending):
        return s, [choice, Log(f"task {choice.batch[0].id[:8]} cannot run: {choice.note}")]
    t, batch = choice
    return replace(s, launching=True), [ReserveAndSpawn(t, batch)]


def _begin_stop(s: Machine, now: float, fatal: str | None) -> Result:
    cmds: list[Command] = []
    if fatal and not s.fatal:
        cmds.append(Log(fatal))
    s = replace(s, stopping=True, launching=False, fatal=s.fatal or fatal)
    if not s.running:
        return s, cmds + [Exit(1 if s.fatal else 0)]
    if s.stop_sent_at is None:
        cmds.append(Log(f"stopping; terminating {len(s.running)} running process group(s)"))
        cmds += [Signal(pid, SIGTERM) for pid in s.running]
        s = replace(s, stop_sent_at=now)
    return s, cmds


def _escalate_stop(s: Machine, now: float) -> Result:
    if s.stop_sent_at is not None and now - s.stop_sent_at > s.kill_grace:
        return s, [Signal(pid, SIGKILL) for pid in s.running]
    return s, []


def _handle_cancels(s: Machine, view: View, now: float) -> Result:
    cmds: list[Command] = []
    running = dict(s.running)
    for pid, r in s.running.items():
        if not any(t.rowid in view.cancel_requested for t in r.tasks):
            continue
        if r.cancel_sent_at is None:
            cmds.append(Signal(pid, SIGTERM))
            running[pid] = replace(r, cancel_sent_at=now)
        elif now - r.cancel_sent_at > s.kill_grace:
            cmds.append(Signal(pid, SIGKILL))
    return replace(s, running=running), cmds


def _reap(s: Machine, view: View, r: Running, status: int) -> Result:
    cmds: list[Command] = [Finish(tuple(outcomes(r, view.rows, status)))]
    s = replace(s, running=_without(s.running, r.pid), refused=False)
    if s.stopping and not s.running:
        cmds.append(Exit(1 if s.fatal else 0))
    return s, cmds


# ------------------------------------------------------------------ update


def update(s: Machine, view: View, ev: Event, now: float) -> Result:
    match ev:
        case Tick():
            if s.stopping:
                return _escalate_stop(s, now)
            s, cmds = _handle_cancels(s, view, now)
            s, more = _maybe_launch(replace(s, refused=False), view)
            return s, cmds + more

        case StopRequested():
            return _begin_stop(s, now, None)

        case ReservedGone(reason):
            return _begin_stop(s, now, f"reserved unavailable: {reason}")

        case SentinelExpired(reason):
            return _begin_stop(s, now, f"reserved restarted: {reason}")

        case Launched(batch, pid, log_path):
            r = Running(batch, pid, log_path)
            s = replace(s, launching=False, running=_with(s.running, r))
            cmds: list[Command] = [Claim(batch, pid, log_path)]
            if s.stopping:
                # Stop arrived while the reservation was in flight; the claim
                # must still happen so the exit gets recorded.
                cmds.append(Signal(pid, SIGTERM))
                s = replace(s, stop_sent_at=s.stop_sent_at if s.stop_sent_at is not None else now)
            return s, cmds

        case Claimed(pid):
            r = s.running.get(pid)
            if r is None:
                return s, []
            r = replace(r, claimed=True)
            s = replace(s, running=_with(s.running, r))
            if r.exit_status is not None:
                return _reap(s, view, r, r.exit_status)
            return _maybe_launch(s, view)

        case ClaimFailed(pid):
            r = s.running.get(pid)
            if r is None:
                return s, []
            s = replace(s, running=_without(s.running, pid))
            cmds = [] if r.exit_status is not None else [Signal(pid, SIGKILL)]
            s, more = _maybe_launch(s, view)
            return s, cmds + more

        case Refused():
            return replace(s, launching=False, refused=True), []

        case SpawnFailed(batch, exit_code, log_path):
            s = replace(s, launching=False)
            return s, [FailPending(batch, exit_code, log_path=log_path),
                       Log(f"task {batch[0].id[:8]} failed to start (exit {exit_code})")]

        case PendingFailed():
            return _maybe_launch(s, view)

        case ChildExited(pid, status):
            r = s.running.get(pid)
            if r is None:
                return s, []  # a child we killed after a failed claim, or not ours
            if not r.claimed:
                r = replace(r, exit_status=status)
                return replace(s, running=_with(s.running, r)), []
            s, cmds = _reap(s, view, r, status)
            s, more = _maybe_launch(s, view)
            return s, cmds + more

    raise TypeError(f"unknown event {ev!r}")

