"""Submission and type watcher (PLAN 8.2, `task watch`)."""

from __future__ import annotations

import sys
import time
from typing import IO

from backlog import format
from backlog.model import BySubmission, ByType, Selector, State

POLL = 1.0


def exit_code(failed: int) -> int:
    return 254 if failed > 253 else failed


def run(store, selector: Selector, out: IO[str], err: IO[str] | None = None, poll: float = POLL,
        sleep=time.sleep) -> int:
    """Print tasks as they finish; return parallel's exit status. `selector` is already resolved.
    `store` is anything with the `store.Store` methods, local or over the socket."""
    err = err or sys.stderr
    if isinstance(selector, BySubmission):
        watched = list(store.task_ids(selector))
        grow = None
        label, reattach, cancel = f"submission {format.short(selector.id)}", f"-s {format.short(selector.id)}", f"-s {format.short(selector.id)}"
    else:
        watched = store.active_task_ids(selector.name)
        if not watched:
            print(f"{selector.name}: nothing pending", file=out)
            return 0
        grow = selector.name
        label = reattach = cancel = selector.name
    watched_set = set(watched)
    reported: set[str] = set()
    succeeded = failed = 0
    try:
        while True:
            if grow is not None:
                for tid in store.active_task_ids(grow):
                    if tid not in watched_set:
                        watched_set.add(tid)
                        watched.append(tid)
            total = len(watched)
            for t in store.finished_tasks(watched):
                if t.id in reported:
                    continue
                reported.add(t.id)
                if t.state == State.SUCCESS:
                    succeeded += 1
                else:
                    failed += 1
                line = [format.progress(len(reported), total), *format.task_row(t)]
                print("  ".join(line), file=out)
                out.flush()
            if len(reported) >= total:
                break
            sleep(poll)
    except KeyboardInterrupt:
        print(
            f"\ndetached from {label}; backlog task watch {reattach} to reattach,"
            f" backlog task cancel {cancel} to stop it",
            file=err,
        )
        return 130
    print(f"{succeeded} succeeded, {failed} failed", file=out)
    out.flush()
    return exit_code(failed)
