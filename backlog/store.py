"""Everything the CLI may ask of the daemon, as one interface (PLAN 8.0).

`LocalStore` is the daemon-side implementation over sqlite and the logs
directory. `client.Client` implements the same methods over the socket. The
CLI and the watcher are written against the interface and do not care which
they hold. `create_submission` takes the submitter's uid from the server, not
from the caller.
"""

from __future__ import annotations

import glob
import os
import pwd
from collections.abc import Iterable
from typing import Protocol

from backlog import db, paths
from backlog.model import Selector, State, Submission, Task, Type


class Store(Protocol):
    def get_type(self, name: str) -> Type | None: ...
    def require_type(self, name: str) -> Type: ...
    def list_types(self) -> list[Type]: ...
    def put_type(self, t: Type, replace: bool) -> bool: ...
    def create_submission(self, t: Type, cwd: str, tasks: list[list[str]]) -> str: ...
    def get_submission(self, sid: str) -> Submission | None: ...
    def list_submissions(self, type_name: str | None = None) -> list[dict]: ...
    def resolve_id(self, table: str, prefix: str) -> str: ...
    def resolve_selector(self, selector: Selector) -> Selector: ...
    def tasks(self, selector: Selector, states: Iterable[State] | None = None) -> list[Task]: ...
    def get_task(self, task_id: str) -> Task | None: ...
    def finished_tasks(self, ids: Iterable[str]) -> list[Task]: ...
    def active_task_ids(self, type_name: str) -> list[str]: ...
    def task_ids(self, selector: Selector) -> list[str]: ...
    def clear(self, selector: Selector, states: Iterable[State] | None) -> list[Task]: ...
    def resubmit_rows(self, victims: list[Task], batch: bool) -> None: ...
    def resubmit(self, selector: Selector, states: Iterable[State] | None, batch: bool) -> list[Task]: ...
    def cancel_rows(self, victims: list[Task]) -> tuple[list[Task], list[Task]]: ...
    def cancel(self, selector: Selector, states: Iterable[State] | None) -> tuple[list[Task], list[Task]]: ...
    def read_logs(self, task_id: str, all: bool) -> list[tuple[str, str]]: ...
    def log_paths(self, task_id: str, all: bool = False) -> list[str]: ...


METHODS = frozenset(n for n in Store.__dict__ if not n.startswith("_"))


def username(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


class LocalStore:
    """The daemon's view. `uid` is who the current request came from."""

    def __init__(self, conn, dbpath: str, uid: int | None = None) -> None:
        self.conn = conn
        self.dbpath = dbpath
        self.uid = os.getuid() if uid is None else uid

    def as_user(self, uid: int) -> "LocalStore":
        return LocalStore(self.conn, self.dbpath, uid)

    # -- plain delegations
    def get_type(self, name): return db.get_type(self.conn, name)
    def require_type(self, name): return db.require_type(self.conn, name)
    def list_types(self): return db.list_types(self.conn)
    def put_type(self, t, replace): return db.put_type(self.conn, t, replace)
    def get_submission(self, sid): return db.get_submission(self.conn, sid)
    def resolve_id(self, table, prefix): return db.resolve_id(self.conn, table, prefix)
    def resolve_selector(self, selector): return db.resolve_selector(self.conn, selector)
    def tasks(self, selector, states=None): return db.tasks(self.conn, selector, states)
    def get_task(self, task_id): return db.get_task(self.conn, task_id)
    def finished_tasks(self, ids): return db.finished_tasks(self.conn, ids)
    def active_task_ids(self, type_name): return db.active_task_ids(self.conn, type_name)
    def task_ids(self, selector): return db.task_ids(self.conn, selector)
    def resubmit_rows(self, victims, batch): return db.resubmit_rows(self.conn, victims, batch)
    def resubmit(self, selector, states, batch): return db.resubmit(self.conn, selector, states, batch)
    def cancel_rows(self, victims): return db.cancel_rows(self.conn, victims)
    def cancel(self, selector, states): return db.cancel(self.conn, selector, states)

    # -- the ones that know who is asking or touch files
    def create_submission(self, t, cwd, tasks):
        return db.create_submission(self.conn, t, cwd, tasks, uid=self.uid, user=username(self.uid))

    def list_submissions(self, type_name=None):
        return [dict(r) for r in db.list_submissions(self.conn, type_name)]

    def clear(self, selector, states):
        victims = db.clear(self.conn, selector, states)
        candidates: set[str] = set()
        for t in victims:
            if t.log:
                candidates.add(t.log)
            candidates.update(glob.glob(paths.log_path(self.dbpath, t.id, "*")))
        for p in candidates - db.logs_in_use(self.conn, candidates):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
        return victims

    def log_paths(self, task_id, all=False):
        """Return metadata only; local CLIs open the output files themselves."""
        t = db.get_task(self.conn, task_id)
        if t is None:
            raise db.DbError(f"no task {task_id}")
        files = sorted(glob.glob(paths.log_path(self.dbpath, t.id, "*")), key=os.path.getmtime) if all else []
        if t.log and t.log not in files and os.path.exists(t.log):
            files.append(t.log)
        return [os.path.abspath(p) for p in files]

    def read_logs(self, task_id, all):
        """Compatibility for older clients. New clients use log_paths."""
        files = self.log_paths(task_id, all)
        if not files:
            raise db.DbError("no log yet")
        out = []
        for p in files:
            with open(p, "rb") as f:
                out.append((os.path.basename(p), f.read().decode("utf-8", errors="replace")))
        return out
