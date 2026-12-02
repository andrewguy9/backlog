"""Schema and every SQL statement (PLAN section 4 and 8.3)."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from backlog.model import (
    TERMINAL,
    BySubmission,
    ByType,
    Selector,
    State,
    Submission,
    Task,
    Type,
    check_transition,
    dumps,
    now,
)

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS types (
    name         TEXT PRIMARY KEY,
    requirements TEXT    NOT NULL,
    script       TEXT    NOT NULL,
    arity        INTEGER NOT NULL,
    priority     INTEGER NOT NULL DEFAULT 0,
    max_args     INTEGER,
    fill         INTEGER NOT NULL DEFAULT 0,
    venv         TEXT,
    created_at   TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    id           TEXT PRIMARY KEY,
    type         TEXT NOT NULL REFERENCES types(name),
    cwd          TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    rowid            INTEGER PRIMARY KEY AUTOINCREMENT,
    id               TEXT    NOT NULL UNIQUE,
    submission       TEXT    NOT NULL REFERENCES submissions(id),
    type             TEXT    NOT NULL REFERENCES types(name),
    args             TEXT    NOT NULL,
    cwd              TEXT    NOT NULL,
    state            TEXT    NOT NULL,
    priority         INTEGER NOT NULL,
    exit_code        INTEGER,
    signal           INTEGER,
    pid              INTEGER,
    log              TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    solo             INTEGER NOT NULL DEFAULT 0,
    submitted_at     TEXT    NOT NULL,
    started_at       TEXT,
    finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS tasks_queue ON tasks (state, priority DESC, rowid ASC);
CREATE INDEX IF NOT EXISTS tasks_submission ON tasks (submission);
"""

MIN_PREFIX = 4


class DbError(Exception):
    """A refused request: unknown name or id, ambiguous prefix, illegal state."""


class SchemaTooNew(DbError):
    pass


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)  # executescript manages its own transaction
    with write(conn):
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        elif int(row["value"]) > SCHEMA_VERSION:
            raise SchemaTooNew(f"database schema {row['value']} is newer than this backlog ({SCHEMA_VERSION})")


def open_db(path: str) -> sqlite3.Connection:
    conn = connect(path)
    init(conn)
    return conn


@contextmanager
def write(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# ---------------------------------------------------------------- types


def get_type(conn, name: str) -> Type | None:
    r = conn.execute("SELECT * FROM types WHERE name=?", (name,)).fetchone()
    return Type.from_row(r) if r else None


def require_type(conn, name: str) -> Type:
    t = get_type(conn, name)
    if t is None:
        raise DbError(f"no type named {name!r}")
    return t


def list_types(conn) -> list[Type]:
    return [Type.from_row(r) for r in conn.execute("SELECT * FROM types ORDER BY name")]


def put_type(conn, t: Type, replace: bool) -> bool:
    """Insert or, with replace, update. Returns True if an existing type was replaced."""
    with write(conn):
        exists = conn.execute("SELECT 1 FROM types WHERE name=?", (t.name,)).fetchone() is not None
        if exists and not replace:
            raise DbError(f"type {t.name!r} exists; use --replace")
        conn.execute(
            "INSERT OR REPLACE INTO types (name, requirements, script, arity, priority, max_args, fill, venv, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (t.name, t.requirements, dumps(t.script), t.arity, t.priority, t.max_args, int(t.fill), t.venv, t.created_at),
        )
        if exists:
            conn.execute("UPDATE tasks SET priority=? WHERE type=? AND state='pending'", (t.priority, t.name))
        return exists


# ---------------------------------------------------------------- submissions


def create_submission(conn, t: Type, cwd: str, tasks: list[list[str]]) -> str:
    sid = str(uuid.uuid4())
    ts = now()
    with write(conn):
        conn.execute("INSERT INTO submissions (id, type, cwd, created_at) VALUES (?,?,?,?)", (sid, t.name, cwd, ts))
        conn.executemany(
            "INSERT INTO tasks (id, submission, type, args, cwd, state, priority, submitted_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [(str(uuid.uuid4()), sid, t.name, dumps(args), cwd, State.PENDING, t.priority, ts) for args in tasks],
        )
    return sid


def get_submission(conn, sid: str) -> Submission | None:
    r = conn.execute("SELECT * FROM submissions WHERE id=?", (sid,)).fetchone()
    return Submission(r["id"], r["type"], r["cwd"], r["created_at"]) if r else None


def list_submissions(conn, type_name: str | None = None) -> list[sqlite3.Row]:
    """Rows: id, type, created_at, total, done, failed. Newest first."""
    sql = """
        SELECT s.id, s.type, s.created_at,
               COUNT(t.rowid) AS total,
               SUM(t.state IN ('success','failure','cancelled')) AS done,
               SUM(t.state IN ('failure','cancelled')) AS failed
        FROM submissions s LEFT JOIN tasks t ON t.submission = s.id
        {where}
        GROUP BY s.id HAVING total > 0
        ORDER BY s.created_at DESC, s.rowid DESC
    """
    if type_name is None:
        return conn.execute(sql.format(where="")).fetchall()
    return conn.execute(sql.format(where="WHERE s.type = ?"), (type_name,)).fetchall()


def _delete_empty_submissions(conn) -> None:
    conn.execute("DELETE FROM submissions WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.submission = submissions.id)")


# ---------------------------------------------------------------- ids


def resolve_id(conn, table: str, prefix: str) -> str:
    assert table in ("tasks", "submissions")
    noun = "task" if table == "tasks" else "submission"
    if len(prefix) < MIN_PREFIX:
        raise DbError(f"{noun} id prefix {prefix!r} is too short; give at least {MIN_PREFIX} characters")
    rows = [r["id"] for r in conn.execute(f"SELECT id FROM {table} WHERE id LIKE ? || '%'", (prefix,))]
    if prefix in rows:
        return prefix
    if not rows:
        raise DbError(f"no {noun} matches {prefix!r}")
    if len(rows) > 1:
        raise DbError(f"{prefix!r} is ambiguous: " + ", ".join(sorted(rows)))
    return rows[0]


def resolve_selector(conn, selector: Selector) -> Selector:
    """Check a type exists or expand a submission prefix."""
    if isinstance(selector, ByType):
        require_type(conn, selector.name)
        return selector
    return BySubmission(resolve_id(conn, "submissions", selector.id))


# ---------------------------------------------------------------- tasks


def _where(selector: Selector, states: Iterable[State] | None) -> tuple[str, list]:
    clauses, params = [], []
    if isinstance(selector, ByType):
        clauses.append("type = ?")
        params.append(selector.name)
    else:
        clauses.append("submission = ?")
        params.append(selector.id)
    if states is not None:
        states = list(states)
        clauses.append("state IN (%s)" % ",".join("?" * len(states)))
        params.extend(str(s) for s in states)
    return " AND ".join(clauses), params


def tasks(conn, selector: Selector, states: Iterable[State] | None = None) -> list[Task]:
    where, params = _where(selector, states)
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE {where} ORDER BY rowid ASC",
        params,
    )
    return [Task.from_row(r) for r in rows]


def get_task(conn, task_id: str) -> Task | None:
    r = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return Task.from_row(r) if r else None


def tasks_by_rowid(conn, rowids: Iterable[int]) -> list[Task]:
    rowids = list(rowids)
    if not rowids:
        return []
    q = ",".join("?" * len(rowids))
    return [Task.from_row(r) for r in conn.execute(f"SELECT * FROM tasks WHERE rowid IN ({q}) ORDER BY rowid", rowids)]


def finished_tasks(conn, ids: Iterable[str]) -> list[Task]:
    """The given tasks that are in a terminal state, ordered by finished_at."""
    ids = list(ids)
    out: list[Task] = []
    for i in range(0, len(ids), 500):
        part = ids[i : i + 500]
        q = ",".join("?" * len(part))
        out.extend(
            Task.from_row(r)
            for r in conn.execute(
                f"SELECT * FROM tasks WHERE id IN ({q}) AND state IN ('success','failure','cancelled')", part
            )
        )
    out.sort(key=lambda t: (t.finished_at or "", t.rowid))
    return out


def active_task_ids(conn, type_name: str) -> list[str]:
    return [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM tasks WHERE type=? AND state IN ('pending','in_progress') ORDER BY rowid", (type_name,)
        )
    ]


def task_ids(conn, selector: Selector) -> list[str]:
    where, params = _where(selector, None)
    return [r["id"] for r in conn.execute(f"SELECT id FROM tasks WHERE {where} ORDER BY rowid", params)]


# ---------------------------------------------------------------- CLI mutations


def clear(conn, selector: Selector, states: Iterable[State] | None) -> list[Task]:
    """Delete matching rows that are not in_progress. Returns what was deleted."""
    allowed = [s for s in State if s != State.IN_PROGRESS]
    states = [s for s in (states or allowed) if s != State.IN_PROGRESS]
    with write(conn):
        victims = tasks(conn, selector, states)
        if victims:
            q = ",".join("?" * len(victims))
            conn.execute(f"DELETE FROM tasks WHERE rowid IN ({q})", [t.rowid for t in victims])
        _delete_empty_submissions(conn)
    return victims


def logs_in_use(conn, paths: Iterable[str]) -> set[str]:
    paths = list(paths)
    if not paths:
        return set()
    q = ",".join("?" * len(paths))
    return {r["log"] for r in conn.execute(f"SELECT log FROM tasks WHERE log IN ({q})", paths)}


def resubmit_rows(conn, victims: list[Task], batch: bool) -> None:
    """failure/cancelled -> pending. Caller has selected the rows."""
    for t in victims:
        check_transition(t.state, State.PENDING)
    with write(conn):
        for t in victims:
            n = conn.execute(
                "UPDATE tasks SET state='pending', exit_code=NULL, signal=NULL, pid=NULL, started_at=NULL,"
                " finished_at=NULL, cancel_requested=0, solo=? WHERE rowid=? AND state=?",
                (0 if batch else 1, t.rowid, str(t.state)),
            ).rowcount
            if n != 1:
                raise DbError(f"task {t.id[:8]} changed state while resubmitting")


def resubmit(conn, selector: Selector, states: Iterable[State] | None, batch: bool) -> list[Task]:
    states = list(states or [State.FAILURE, State.CANCELLED])
    victims = tasks(conn, selector, states)
    resubmit_rows(conn, victims, batch)
    return victims


def cancel_rows(conn, victims: list[Task]) -> tuple[list[Task], list[Task]]:
    """pending -> cancelled; in_progress -> cancel_requested. Returns (cancelled, requested)."""
    cancelled, requested = [], []
    ts = now()
    with write(conn):
        for t in victims:
            if t.state == State.PENDING:
                conn.execute(
                    "UPDATE tasks SET state='cancelled', finished_at=? WHERE rowid=? AND state='pending'", (ts, t.rowid)
                )
                cancelled.append(t)
            elif t.state == State.IN_PROGRESS:
                conn.execute("UPDATE tasks SET cancel_requested=1 WHERE rowid=?", (t.rowid,))
                requested.append(t)
            else:
                raise DbError(f"task {t.id[:8]} is {t.state}; only pending or in_progress tasks can be cancelled")
    return cancelled, requested


def cancel(conn, selector: Selector, states: Iterable[State] | None) -> tuple[list[Task], list[Task]]:
    states = list(states or [State.PENDING, State.IN_PROGRESS])
    return cancel_rows(conn, tasks(conn, selector, states))


# ---------------------------------------------------------------- daemon


def head(conn) -> Task | None:
    r = conn.execute("SELECT * FROM tasks WHERE state='pending' ORDER BY priority DESC, rowid ASC LIMIT 1").fetchone()
    return Task.from_row(r) if r else None


def batch_mates(conn, head_task: Task, limit: int | None) -> list[Task]:
    """Pending tasks that may share the head's invocation (7.4)."""
    if head_task.solo or limit == 0:
        return []
    sql = (
        "SELECT * FROM tasks WHERE state='pending' AND type=? AND cwd=? AND priority=? AND solo=0 AND rowid>?"
        " ORDER BY rowid ASC"
    )
    params: list = [head_task.type, head_task.cwd, head_task.priority, head_task.rowid]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [Task.from_row(r) for r in conn.execute(sql, params)]


def claim(conn, batch: list[Task], pid: int, log: str) -> bool:
    """pending -> in_progress for every row of the batch. False if any row moved."""
    q = ",".join("?" * len(batch))
    with write(conn):
        n = conn.execute(
            f"UPDATE tasks SET state='in_progress', pid=?, log=?, started_at=? WHERE rowid IN ({q}) AND state='pending'",
            [pid, log, now(), *[t.rowid for t in batch]],
        ).rowcount
        if n != len(batch):
            raise _Rollback
    return True


class _Rollback(Exception):
    pass


def try_claim(conn, batch: list[Task], pid: int, log: str) -> bool:
    try:
        return claim(conn, batch, pid, log)
    except _Rollback:
        return False


def finish(conn, outcomes: list[tuple[Task, State, int | None, int | None]]) -> None:
    """Write (task, new_state, exit_code, signal) for every member of a reaped batch."""
    ts = now()
    with write(conn):
        for t, state, exit_code, sig in outcomes:
            check_transition(State.IN_PROGRESS, state)
            if state == State.PENDING:
                conn.execute(
                    "UPDATE tasks SET state='pending', pid=NULL, started_at=NULL, cancel_requested=0"
                    " WHERE rowid=? AND state='in_progress'",
                    (t.rowid,),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET state=?, exit_code=?, signal=?, pid=NULL, finished_at=?, cancel_requested=0"
                    " WHERE rowid=? AND state='in_progress'",
                    (str(state), exit_code, sig, ts, t.rowid),
                )


def fail_pending(conn, batch: list[Task], exit_code: int, log: str | None) -> None:
    """pending -> failure directly, for a launch that never produced a process (126/127)."""
    ts = now()
    with write(conn):
        for t in batch:
            conn.execute(
                "UPDATE tasks SET state='failure', exit_code=?, signal=NULL, pid=NULL, log=COALESCE(?, log),"
                " started_at=?, finished_at=? WHERE rowid=? AND state='pending'",
                (exit_code, log, ts, ts, t.rowid),
            )


def cancel_requested_rowids(conn) -> set[int]:
    return {r["rowid"] for r in conn.execute("SELECT rowid FROM tasks WHERE state='in_progress' AND cancel_requested=1")}


def sweep_orphans(conn) -> list[Task]:
    """in_progress -> failure with no exit code, at daemon startup."""
    ts = now()
    with write(conn):
        orphans = [Task.from_row(r) for r in conn.execute("SELECT * FROM tasks WHERE state='in_progress'")]
        conn.execute(
            "UPDATE tasks SET state='failure', exit_code=NULL, signal=NULL, pid=NULL, finished_at=?, cancel_requested=0"
            " WHERE state='in_progress'",
            (ts,),
        )
    return orphans


__all__ = [n for n in dir() if not n.startswith("_")]
