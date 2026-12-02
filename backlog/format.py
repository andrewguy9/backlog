"""Plain-text output (PLAN section 9)."""

from __future__ import annotations

import shlex
import signal as _signal
from datetime import datetime

from backlog.model import State, Task

SHORT = 8


def short(uuid: str) -> str:
    return uuid[:SHORT]


def table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    widths = [max(len(r[i]) if i < len(r) else 0 for r in rows) for i in range(max(map(len, rows)))]
    out = []
    for r in rows:
        cells = [c.ljust(widths[i]) for i, c in enumerate(r)]
        out.append("  ".join(cells).rstrip())
    return "\n".join(out)


def progress(done: int, total: int) -> str:
    w = len(str(total))
    return f"[{done:>{w}}/{total}]"


def args_text(args: list[str]) -> str:
    return " ".join(shlex.quote(a) if (not a or any(c.isspace() for c in a)) else a for a in args)


def signal_name(num: int) -> str:
    try:
        return _signal.Signals(num).name.removeprefix("SIG")
    except ValueError:
        return str(num)


def outcome(task: Task) -> str:
    """`exit=N` or `signal=NAME` for a failure, else empty."""
    if task.state != State.FAILURE:
        return ""
    if task.signal is not None:
        return f"signal={signal_name(task.signal)}"
    if task.exit_code is not None:
        return f"exit={task.exit_code}"
    return "exit=?"


def state_text(task: Task) -> str:
    if task.state == State.PENDING and task.solo:
        return "pending (solo)"
    return str(task.state)


def task_row(task: Task) -> list[str]:
    row = [short(task.id), args_text(task.args), state_text(task)]
    o = outcome(task)
    if o:
        row.append(o)
    return row


def local_time(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")
