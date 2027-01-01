"""Schema and every SQL statement (PLAN section 4 and 8.3)."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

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

SCHEMA_VERSION = 3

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
    uid          INTEGER NOT NULL DEFAULT -1,
    user         TEXT NOT NULL DEFAULT '',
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
    queued_at        TEXT,
    attempt          INTEGER NOT NULL DEFAULT 0,
    started_at       TEXT,
    finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS tasks_queue ON tasks (state, priority DESC, rowid ASC);
CREATE INDEX IF NOT EXISTS tasks_submission ON tasks (submission);
CREATE INDEX IF NOT EXISTS tasks_type ON tasks (type);
CREATE TABLE IF NOT EXISTS outcomes (
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    recipe TEXT NOT NULL,
    run_id TEXT,
    state TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    PRIMARY KEY (task_id, attempt)
);
CREATE INDEX IF NOT EXISTS outcomes_time ON outcomes (finished_at);
"""

# Capture every terminal transition, including orphan sweeps and launch failures,
# in its caller's transaction. No foreign key: clearing tasks preserves history.
OUTCOME_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS record_outcome AFTER UPDATE OF state ON tasks
WHEN NEW.state IN ('success','failure','cancelled') AND OLD.state != NEW.state
BEGIN
    INSERT OR IGNORE INTO outcomes (task_id, attempt, recipe, run_id, state, finished_at) VALUES
        (NEW.id, NEW.attempt, NEW.type, CASE WHEN OLD.state='in_progress' THEN OLD.log ELSE NULL END,
         NEW.state, NEW.finished_at);
    DELETE FROM outcomes WHERE finished_at < strftime('%Y-%m-%dT%H:%M:%S+00:00', NEW.finished_at, '-1 day');
END
"""

MIN_PREFIX = 4
OVERVIEW_LIMIT = 100
INPUT_PREVIEW = 8  # tasks whose inputs name a submission or recipe in the overview, running first


class DbError(Exception):
    """A refused request: unknown name or id, ambiguous prefix, illegal state."""


class SchemaTooNew(DbError):
    pass


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# version -> statements that bring a database at that version to the next one.
MIGRATIONS: dict[int, list[str]] = {
    1: [
        "ALTER TABLE submissions ADD COLUMN uid INTEGER NOT NULL DEFAULT -1",
        "ALTER TABLE submissions ADD COLUMN user TEXT NOT NULL DEFAULT ''",
    ],
    2: [
        "ALTER TABLE tasks ADD COLUMN queued_at TEXT",
        "ALTER TABLE tasks ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0",
    ],
}


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)  # executescript manages its own transaction
    with write(conn):
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = int(row["value"]) if row else SCHEMA_VERSION
        if version > SCHEMA_VERSION:
            raise SchemaTooNew(f"database schema {version} is newer than this backlog ({SCHEMA_VERSION})")
        while version < SCHEMA_VERSION:
            for stmt in MIGRATIONS[version]:
                conn.execute(stmt)
            version += 1
        conn.execute(
            "INSERT OR REPLACE INTO meta VALUES ('schema_version', :version)", {"version": str(SCHEMA_VERSION)}
        )
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('history_started_at', :now)", {"now": now()})
        conn.execute(OUTCOME_TRIGGER)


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


def _in(name: str, values: Iterable) -> tuple[str, dict]:
    """``IN (:name0, :name1, ...)`` and the dict that binds it."""
    values = list(values)
    params = {f"{name}{i}": v for i, v in enumerate(values)}
    return "(" + ", ".join(f":{k}" for k in params) + ")", params


# ---------------------------------------------------------------- types


def get_type(conn, name: str) -> Type | None:
    r = conn.execute("SELECT * FROM types WHERE name = :name", {"name": name}).fetchone()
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
        exists = conn.execute("SELECT 1 FROM types WHERE name = :name", {"name": t.name}).fetchone() is not None
        if exists and not replace:
            raise DbError(f"type {t.name!r} exists; use --replace")
        conn.execute(
            "INSERT OR REPLACE INTO types (name, requirements, script, arity, priority, max_args, fill, venv, created_at)"
            " VALUES (:name, :requirements, :script, :arity, :priority, :max_args, :fill, :venv, :created_at)",
            {
                "name": t.name, "requirements": t.requirements, "script": dumps(t.script), "arity": t.arity,
                "priority": t.priority, "max_args": t.max_args, "fill": int(t.fill), "venv": t.venv,
                "created_at": t.created_at,
            },
        )
        if exists:
            conn.execute(
                "UPDATE tasks SET priority = :priority WHERE type = :type AND state = 'pending'",
                {"priority": t.priority, "type": t.name},
            )
        return exists


# ---------------------------------------------------------------- submissions


def create_submission(conn, t: Type, cwd: str, tasks: list[list[str]], *, uid: int = -1, user: str = "") -> str:
    """`uid` comes from the socket's peer credentials (store.LocalStore), never from the client.
    The defaults are for daemon-internal and test use only."""
    sid = str(uuid.uuid4())
    ts = now()
    with write(conn):
        conn.execute(
            "INSERT INTO submissions (id, type, cwd, uid, user, created_at)"
            " VALUES (:id, :type, :cwd, :uid, :user, :created_at)",
            {"id": sid, "type": t.name, "cwd": cwd, "uid": uid, "user": user, "created_at": ts},
        )
        conn.executemany(
            "INSERT INTO tasks (id, submission, type, args, cwd, state, priority, submitted_at, queued_at)"
            " VALUES (:id, :submission, :type, :args, :cwd, :state, :priority, :submitted_at, :submitted_at)",
            [
                {
                    "id": str(uuid.uuid4()), "submission": sid, "type": t.name, "args": dumps(args), "cwd": cwd,
                    "state": str(State.PENDING), "priority": t.priority, "submitted_at": ts,
                }
                for args in tasks
            ],
        )
    return sid


def get_submission(conn, sid: str) -> Submission | None:
    r = conn.execute("SELECT * FROM submissions WHERE id = :id", {"id": sid}).fetchone()
    return Submission(r["id"], r["type"], r["cwd"], r["created_at"], r["uid"], r["user"]) if r else None


def list_submissions(conn, type_name: str | None = None) -> list[sqlite3.Row]:
    """Rows: id, type, uid, user, created_at, total, done, failed. Newest first."""
    sql = """
        SELECT s.id, s.type, s.uid, s.user, s.created_at,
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
    return conn.execute(sql.format(where="WHERE s.type = :type"), {"type": type_name}).fetchall()


def _delete_empty_submissions(conn) -> None:
    conn.execute("DELETE FROM submissions WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.submission = submissions.id)")


# ---------------------------------------------------------------- ids


def resolve_id(conn, table: str, prefix: str) -> str:
    assert table in ("tasks", "submissions")
    noun = "task" if table == "tasks" else "submission"
    if len(prefix) < MIN_PREFIX:
        raise DbError(f"{noun} id prefix {prefix!r} is too short; give at least {MIN_PREFIX} characters")
    rows = [r["id"] for r in conn.execute(f"SELECT id FROM {table} WHERE id LIKE :prefix || '%'", {"prefix": prefix})]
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


def _where(selector: Selector, states: Iterable[State] | None) -> tuple[str, dict]:
    clauses, params = [], {}
    if isinstance(selector, ByType):
        clauses.append("type = :type")
        params["type"] = selector.name
    else:
        clauses.append("submission = :submission")
        params["submission"] = selector.id
    if states is not None:
        placeholders, more = _in("state", (str(s) for s in states))
        clauses.append(f"state IN {placeholders}")
        params.update(more)
    return " AND ".join(clauses), params


def tasks(conn, selector: Selector, states: Iterable[State] | None = None) -> list[Task]:
    where, params = _where(selector, states)
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE {where} ORDER BY rowid ASC",
        params,
    )
    return [Task.from_row(r) for r in rows]


def get_task(conn, task_id: str) -> Task | None:
    r = conn.execute("SELECT * FROM tasks WHERE id = :id", {"id": task_id}).fetchone()
    return Task.from_row(r) if r else None


def tasks_by_rowid(conn, rowids: Iterable[int]) -> list[Task]:
    rowids = list(rowids)
    if not rowids:
        return []
    q, params = _in("rowid", rowids)
    return [Task.from_row(r) for r in conn.execute(f"SELECT * FROM tasks WHERE rowid IN {q} ORDER BY rowid", params)]


def finished_tasks(conn, ids: Iterable[str]) -> list[Task]:
    """The given tasks that are in a terminal state, ordered by finished_at."""
    ids = list(ids)
    out: list[Task] = []
    for i in range(0, len(ids), 500):
        part = ids[i : i + 500]
        q, params = _in("id", part)
        out.extend(
            Task.from_row(r)
            for r in conn.execute(
                f"SELECT * FROM tasks WHERE id IN {q} AND state IN ('success','failure','cancelled')", params
            )
        )
    out.sort(key=lambda t: (t.finished_at or "", t.rowid))
    return out


def active_task_ids(conn, type_name: str) -> list[str]:
    return [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM tasks WHERE type = :type AND state IN ('pending','in_progress') ORDER BY rowid",
            {"type": type_name},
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
            q, params = _in("rowid", (t.rowid for t in victims))
            conn.execute(f"DELETE FROM tasks WHERE rowid IN {q}", params)
        _delete_empty_submissions(conn)
    return victims


def logs_in_use(conn, paths: Iterable[str]) -> set[str]:
    paths = list(paths)
    if not paths:
        return set()
    q, params = _in("log", paths)
    return {r["log"] for r in conn.execute(f"SELECT log FROM tasks WHERE log IN {q}", params)}


def resubmit_rows(conn, victims: list[Task], batch: bool) -> None:
    """failure/cancelled -> pending. Caller has selected the rows."""
    for t in victims:
        check_transition(t.state, State.PENDING)
    with write(conn):
        for t in victims:
            n = conn.execute(
                "UPDATE tasks SET state='pending', exit_code=NULL, signal=NULL, pid=NULL, started_at=NULL,"
                " finished_at=NULL, cancel_requested=0, solo = :solo, queued_at=:now, attempt=attempt+1"
                " WHERE rowid = :rowid AND state = :state",
                {"solo": 0 if batch else 1, "rowid": t.rowid, "state": str(t.state), "now": now()},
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
                    "UPDATE tasks SET state='cancelled', finished_at = :finished_at WHERE rowid = :rowid AND state='pending'",
                    {"finished_at": ts, "rowid": t.rowid},
                )
                cancelled.append(t)
            elif t.state == State.IN_PROGRESS:
                conn.execute("UPDATE tasks SET cancel_requested=1 WHERE rowid = :rowid", {"rowid": t.rowid})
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
        "SELECT * FROM tasks WHERE state='pending' AND type = :type AND cwd = :cwd AND priority = :priority"
        " AND solo=0 AND rowid > :rowid ORDER BY rowid ASC"
    )
    params = {"type": head_task.type, "cwd": head_task.cwd, "priority": head_task.priority, "rowid": head_task.rowid}
    if limit is not None:
        sql += " LIMIT :limit"
        params["limit"] = limit
    return [Task.from_row(r) for r in conn.execute(sql, params)]


def claim(conn, batch: list[Task], pid: int, log: str) -> bool:
    """pending -> in_progress for every row of the batch. False if any row moved."""
    q, params = _in("rowid", (t.rowid for t in batch))
    with write(conn):
        n = conn.execute(
            "UPDATE tasks SET state='in_progress', pid = :pid, log = :log, started_at = :started_at"
            f" WHERE rowid IN {q} AND state='pending'",
            {"pid": pid, "log": log, "started_at": now(), **params},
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
                    "UPDATE tasks SET state='pending', pid=NULL, started_at=NULL, cancel_requested=0,"
                    " queued_at=:now, attempt=attempt+1"
                    " WHERE rowid = :rowid AND state='in_progress'",
                    {"rowid": t.rowid, "now": ts},
                )
            else:
                conn.execute(
                    "UPDATE tasks SET state = :state, exit_code = :exit_code, signal = :signal, pid=NULL,"
                    " finished_at = :finished_at, cancel_requested=0 WHERE rowid = :rowid AND state='in_progress'",
                    {"state": str(state), "exit_code": exit_code, "signal": sig, "finished_at": ts, "rowid": t.rowid},
                )


def fail_pending(conn, batch: list[Task], exit_code: int, log: str | None) -> None:
    """pending -> failure directly, for a launch that never produced a process (126/127)."""
    ts = now()
    with write(conn):
        for t in batch:
            conn.execute(
                "UPDATE tasks SET state='failure', exit_code = :exit_code, signal=NULL, pid=NULL,"
                " log = COALESCE(:log, log), started_at = :ts, finished_at = :ts"
                " WHERE rowid = :rowid AND state='pending'",
                {"exit_code": exit_code, "log": log, "ts": ts, "rowid": t.rowid},
            )


def cancel_requested_rowids(conn) -> set[int]:
    return {r["rowid"] for r in conn.execute("SELECT rowid FROM tasks WHERE state='in_progress' AND cancel_requested=1")}


def overview_rows(conn, captured_at: str) -> dict:
    """One consistent database view; reserved sampling never touches this connection."""
    captured = datetime.fromisoformat(captured_at)
    conn.execute("BEGIN")
    try:
        running = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE state='in_progress' ORDER BY rowid")]
        queues = [dict(r) for r in conn.execute("""
            SELECT ty.name AS recipe, ty.priority,
                   COUNT(DISTINCT CASE WHEN t.state='in_progress' THEN t.log END) AS runs,
                   SUM(CASE WHEN t.state='pending' THEN 1 ELSE 0 END) AS pending,
                   COUNT(t.id) AS total,
                   SUM(CASE WHEN t.state='in_progress' THEN 1 ELSE 0 END) AS running_tasks,
                   SUM(CASE WHEN t.state='success' THEN 1 ELSE 0 END) AS success,
                   SUM(CASE WHEN t.state='failure' THEN 1 ELSE 0 END) AS failure,
                   SUM(CASE WHEN t.state='cancelled' THEN 1 ELSE 0 END) AS cancelled,
                   CASE WHEN SUM(t.state='pending' AND t.queued_at IS NULL) > 0 THEN NULL
                        ELSE MIN(CASE WHEN t.state='pending' THEN t.queued_at END) END AS oldest_queued_at
            FROM types ty LEFT JOIN tasks t ON t.type=ty.name
            GROUP BY ty.name ORDER BY ty.priority DESC, ty.name
        """)]
        upcoming = [dict(r) for r in conn.execute("""
            SELECT id, submission, type AS recipe, priority, queued_at, cwd,
                   substr(args, 1, 4096) AS args_json, length(args)>4096 AS truncated
            FROM tasks WHERE state='pending'
            ORDER BY priority DESC, rowid ASC LIMIT :limit
        """, {"limit": OVERVIEW_LIMIT})]
        submissions = [dict(r) for r in conn.execute("""
            SELECT s.id, s.type AS recipe, s.created_at, s.cwd, ty.priority,
                   COUNT(*) AS total,
                   COUNT(DISTINCT CASE WHEN t.state='in_progress' THEN t.log END) AS runs,
                   SUM(t.state='pending') AS pending, SUM(t.state='in_progress') AS running_tasks,
                   SUM(t.state='success') AS success, SUM(t.state='failure') AS failure,
                   SUM(t.state='cancelled') AS cancelled,
                   COUNT(*) OVER () AS submission_count
            FROM submissions s JOIN tasks t ON t.submission=s.id JOIN types ty ON ty.name=s.type
            GROUP BY s.id
            ORDER BY (SUM(t.state IN ('pending','in_progress'))>0) DESC, ty.priority DESC,
                     COALESCE(MAX(t.finished_at), s.created_at) DESC, s.id
            LIMIT :limit
        """, {"limit": OVERVIEW_LIMIT})]
        q, params = _in("submission", (s["id"] for s in submissions))
        inputs = [dict(r) for r in conn.execute(f"""
            SELECT submission, substr(args, 1, 4096) AS args_json, length(args)>4096 AS truncated FROM (
                SELECT submission, args, state, ROW_NUMBER() OVER (
                    PARTITION BY submission
                    ORDER BY CASE state WHEN 'in_progress' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, rowid
                ) AS position FROM tasks WHERE submission IN {q}
            ) WHERE position <= :per ORDER BY submission, position
        """, {**params, "per": INPUT_PREVIEW})] if submissions else []
        history = conn.execute("SELECT value FROM meta WHERE key='history_started_at'").fetchone()[0]
        windows = []
        for minutes in (15, 60, 1440):
            cutoff = (captured-timedelta(minutes=minutes)).isoformat(timespec="seconds")
            outcomes = [dict(r) for r in conn.execute("""
                SELECT recipe, SUM(state='success') AS success, SUM(state='failure') AS failure,
                       SUM(state='cancelled') AS cancelled FROM outcomes
                WHERE finished_at >= :cutoff AND finished_at <= :captured
                GROUP BY recipe ORDER BY recipe
            """, {"cutoff": cutoff, "captured": captured_at})]
            windows.append({"minutes": minutes, "covered_seconds": min(minutes*60, max(0,
                (captured-datetime.fromisoformat(history)).total_seconds())), "outcomes": outcomes})
        return {"running": running, "queues": queues, "windows": windows,
                "upcoming": upcoming, "submissions": submissions, "inputs": inputs,
                "submission_count": submissions[0]["submission_count"] if submissions else 0}
    finally:
        conn.execute("ROLLBACK")  # read transaction only


def sweep_orphans(conn) -> list[Task]:
    """in_progress -> failure with no exit code, at daemon startup."""
    ts = now()
    with write(conn):
        orphans = [Task.from_row(r) for r in conn.execute("SELECT * FROM tasks WHERE state='in_progress'")]
        conn.execute(
            "UPDATE tasks SET state='failure', exit_code=NULL, signal=NULL, pid=NULL, finished_at = :finished_at,"
            " cancel_requested=0 WHERE state='in_progress'",
            {"finished_at": ts},
        )
    return orphans


__all__ = [n for n in dir() if not n.startswith("_")]
