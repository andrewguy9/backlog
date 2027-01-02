"""Local log readers. The socket supplies paths; file descriptors carry output."""

from __future__ import annotations

import codecs
import os
import time
from contextlib import ExitStack
from typing import IO

from backlog import db, format
from backlog.model import State

CHUNK = 64 * 1024
POLL = 0.2


def snapshot(paths: list[str], out: IO[str], *, headers: bool = False) -> None:
    """Copy logs without loading them into an RPC response or into memory."""
    for path in dict.fromkeys(paths):
        with open(path, encoding="utf-8", errors="replace") as source:
            if headers:
                print(f"==> {os.path.basename(path)} <==", file=out)
            while text := source.read(CHUNK):
                out.write(text)
    out.flush()


def follow(store, task_ids: list[str], out: IO[str], err: IO[str], *,
           all: bool = False, label: str, reattach: str, cancel: str) -> int:
    """Replay and follow a fixed selection of tasks until Ctrl-C.

    Pending tasks are resolved as they launch. Each task then stays pinned to
    that run; after every path is resolved, following needs only local reads.
    Shared batch paths are opened once. Each file has its own UTF-8 decoder
    so a character split across writes survives temporary EOF.
    """
    waiting = dict.fromkeys(task_ids)
    readers = {}
    next_discovery = 0.0
    last_path = None
    line_ended = True
    try:
        with ExitStack() as opened:
            while True:
                if waiting and time.monotonic() >= next_discovery:
                    for task_id in list(waiting):
                        task = store.get_task(task_id)
                        if task is None:
                            raise db.DbError(f"no task {task_id}; it may have been cleared")
                        # Resubmission retains the previous log. Wait for a
                        # new run instead of attaching to that old attempt.
                        if task.state == State.PENDING:
                            continue
                        paths = store.log_paths(task_id, all)
                        for path in paths:
                            if path not in readers:
                                source = opened.enter_context(open(path, "rb"))
                                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                                readers[path] = source, decoder
                        if not paths:
                            print(f"task {format.short(task_id)}: no log ({task.state})", file=err)
                        del waiting[task_id]
                    next_discovery = time.monotonic() + POLL
                    if not waiting and not readers:
                        raise db.DbError("no log yet")
                had_data = False
                for path, (source, decoder) in readers.items():
                    data = source.read(CHUNK)
                    if not data:
                        continue  # EOF is temporary, even after job completion.
                    had_data = True
                    text = decoder.decode(data)
                    if not text:
                        continue
                    if (all or len(task_ids) > 1 or len(readers) > 1) and last_path != path:
                        if not line_ended:
                            out.write("\n")
                        print(f"==> {os.path.basename(path)} <==", file=out)
                    out.write(text)
                    out.flush()
                    line_ended = text.endswith("\n")
                    last_path = path
                if not had_data:
                    time.sleep(POLL)
    except KeyboardInterrupt:
        history = "--all " if all else ""
        print(f"\ndetached from {label}; backlog task logs -f {history}{reattach} to reattach,"
              f" backlog task cancel {cancel} to stop it", file=err)
        return 130
