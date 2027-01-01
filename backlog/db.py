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

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS types (
    name         TEXT    NOT NULL,
    requirements TEXT    NOT NULL,
    script       TEXT    NOT NULL,
    arity        INTEGER NOT NULL,
    priority     INTEGER NOT NULL DEFAULT 0,
    max_args     INTEGER,
    fill         INTEGER NOT NULL DEFAULT 0,
    venv         TEXT,
    uid          INTEGER NOT NULL DEFAULT -1,
    created_at   TEXT    NOT NULL,
    PRIMARY KEY (uid, name)
);
CREATE TABLE IF NOT EXISTS submissions (
    id           TEXT PRIMARY KEY,
    type         TEXT NOT NULL,
    cwd          TEXT NOT NULL,
    uid          INTEGER NOT NULL DEFAULT -1,
    user         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    rowid            INTEGER PRIMARY KEY AUTOINCREMENT,
    id               TEXT    NOT NULL UNIQUE,
    submission       TEXT    NOT NULL REFERENCES submissions(id),
    type             TEXT    NOT NULL,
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
    uid              INTEGER NOT NULL DEFAULT -1,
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
        "ALTER TABLE types ADD COLUMN uid INTEGER NOT NULL DEFAULT -1",
        "ALTER TABLE tasks ADD COLUMN uid INTEGER NOT NULL DEFAULT -1",
    ],
}


def _migrate_type_names(conn: sqlite3.Connection) -> None:
    """Version 3 -> 4: types are named within a uid, not the whole database.

    Rebuild the child tables as well, dropping their name-only foreign keys to
    types. A composite FOREIGN KEY (uid, type) REFERENCES types(uid, name)
    would be valid SQLite; we choose not to carry one, because a type that
    vanishes under a pending task is already a handled case (FailPending 126,
    "no longer exists") and ownership is checked at submission and at launch.
    Retain the task -> submission foreign key and all rowids. The caller
    disables foreign keys for this transaction, then checks them.
    """
    columns = {
        "types": "name, requirements, script, arity, priority, max_args, fill, venv, uid, created_at",
        "submissions": "id, type, cwd, uid, user, created_at",
        "tasks": ("rowid, id, submission, type, args, cwd, state, priority, exit_code, signal, pid, log, "
                  "cancel_requested, solo, uid, submitted_at, started_at, finished_at"),
    }
    for table, names in columns.items():
        ddl = next(stmt for stmt in SCHEMA.split(";") if f"CREATE TABLE IF NOT EXISTS {table} (" in stmt)
        conn.execute(ddl.replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {table}_v4 ("))
        conn.execute(f"INSERT INTO {table}_v4 ({names}) SELECT {names} FROM {table}")
    for table in ("tasks", "submissions", "types"):
        conn.execute(f"DROP TABLE {table}")
    for table in ("types", "submissions", "tasks"):
        conn.execute(f"ALTER TABLE {table}_v4 RENAME TO {table}")
    conn.execute("CREATE INDEX tasks_queue ON tasks (state, priority DESC, rowid ASC)")
    conn.execute("CREATE INDEX tasks_submission ON tasks (submission)")


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)  # executescript manages its own transaction
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    version = int(row["value"]) if row else SCHEMA_VERSION
    if version > SCHEMA_VERSION:
        raise SchemaTooNew(f"database schema {version} is newer than this backlog ({SCHEMA_VERSION})")
    # SQLite cannot rebuild a referenced table while FK checks are enabled.
    # PRAGMA foreign_keys must change outside the write transaction.
    migrating = version < SCHEMA_VERSION
    if migrating:
        conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with write(conn):
            while version < SCHEMA_VERSION:
                if version == 3:
                    _migrate_type_names(conn)
                else:
                    for stmt in MIGRATIONS[version]:
                        conn.execute(stmt)
                version += 1
            if migrating and conn.execute("PRAGMA foreign_key_check").fetchone():
                raise DbError("database has broken foreign key references after migration")
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES ('schema_version', :version)", {"version": str(SCHEMA_VERSION)}
            )
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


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


def _owned(uid: int, table: str = "") -> tuple[str, dict]:
    """``AND uid = :uid``: the caller's view is scoped to one owner.

    Every function the Store exposes requires `uid`, and `store.LocalStore`
    passes the caller's. The scheduler's own reads are the separate functions
    in the daemon section below; they see every row, and the machine judges
    ownership (policy.launch_refusal) rather than this layer.
    """
    return f" AND {table}uid = :uid", {"uid": uid}


# ---------------------------------------------------------------- types


def get_type(conn, name: str, *, uid: int) -> Type | None:
    scope, more = _owned(uid)
    r = conn.execute(f"SELECT * FROM types WHERE name = :name{scope}", {"name": name, **more}).fetchone()
    return Type.from_row(r) if r else None


def require_type(conn, name: str, *, uid: int) -> Type:
    t = get_type(conn, name, uid=uid)
    if t is None:
        raise DbError(f"no type named {name!r}")
    return t


def list_types(conn, *, uid: int) -> list[Type]:
    scope, more = _owned(uid)
    return [Type.from_row(r) for r in conn.execute(f"SELECT * FROM types WHERE 1=1{scope} ORDER BY name", more)]


def put_type(conn, t: Type, replace: bool, *, uid: int) -> bool:
    """Insert or replace a type belonging to uid, independent of other users."""
    with write(conn):
        row = conn.execute("SELECT 1 FROM types WHERE name = :name AND uid = :uid", {"name": t.name, "uid": uid}).fetchone()
        exists = row is not None
        if exists and not replace:
            raise DbError(f"type {t.name!r} exists; use --replace")
        conn.execute(
            "INSERT OR REPLACE INTO types (name, requirements, script, arity, priority, max_args, fill, venv, uid, created_at)"
            " VALUES (:name, :requirements, :script, :arity, :priority, :max_args, :fill, :venv, :uid, :created_at)",
            {
                "name": t.name, "requirements": t.requirements, "script": dumps(t.script), "arity": t.arity,
                "priority": t.priority, "max_args": t.max_args, "fill": int(t.fill), "venv": t.venv,
                "uid": uid, "created_at": t.created_at,
            },
        )
        if exists:
            conn.execute(
                "UPDATE tasks SET priority = :priority WHERE type = :type AND state = 'pending' AND uid = :uid",
                {"priority": t.priority, "type": t.name, "uid": uid},
            )
        return exists


# ---------------------------------------------------------------- submissions


def create_submission(conn, t: Type, cwd: str, tasks: list[list[str]], *, uid: int, user: str = "") -> str:
    """`uid` is the owner of the submission and of every task in it. It comes
    from the socket's peer credentials (store.LocalStore), never from the client."""
    sid = str(uuid.uuid4())
    ts = now()
    with write(conn):
        # A Type is sent over the socket and can be forged or stale. Resolve it
        # under this owner's identity before inserting anything, and use the
        # database's priority rather than the client's copy.
        owned_type = require_type(conn, t.name, uid=uid)
        conn.execute(
            "INSERT INTO submissions (id, type, cwd, uid, user, created_at)"
            " VALUES (:id, :type, :cwd, :uid, :user, :created_at)",
            {"id": sid, "type": t.name, "cwd": cwd, "uid": uid, "user": user, "created_at": ts},
        )
        conn.executemany(
            "INSERT INTO tasks (id, submission, type, args, cwd, state, priority, uid, submitted_at)"
            " VALUES (:id, :submission, :type, :args, :cwd, :state, :priority, :uid, :submitted_at)",
            [
                {
                    "id": str(uuid.uuid4()), "submission": sid, "type": t.name, "args": dumps(args), "cwd": cwd,
                    "state": str(State.PENDING), "priority": owned_type.priority, "uid": uid, "submitted_at": ts,
                }
                for args in tasks
            ],
        )
    return sid


def get_submission(conn, sid: str, *, uid: int) -> Submission | None:
    scope, more = _owned(uid)
    r = conn.execute(f"SELECT * FROM submissions WHERE id = :id{scope}", {"id": sid, **more}).fetchone()
    return Submission(r["id"], r["type"], r["cwd"], r["created_at"], r["uid"], r["user"]) if r else None


def list_submissions(conn, type_name: str | None = None, *, uid: int) -> list[sqlite3.Row]:
    """Rows: id, type, uid, user, created_at, total, done, failed. Newest first."""
    scope, params = _owned(uid, "s.")
    sql = f"""
        SELECT s.id, s.type, s.uid, s.user, s.created_at,
               COUNT(t.rowid) AS total,
               SUM(t.state IN ('success','failure','cancelled')) AS done,
               SUM(t.state IN ('failure','cancelled')) AS failed
        FROM submissions s LEFT JOIN tasks t ON t.submission = s.id AND t.uid = s.uid
        WHERE 1=1{scope} {{type}}
        GROUP BY s.id HAVING total > 0
        ORDER BY s.created_at DESC, s.rowid DESC
    """
    if type_name is None:
        return conn.execute(sql.format(type=""), params).fetchall()
    return conn.execute(sql.format(type="AND s.type = :type"), {"type": type_name, **params}).fetchall()


def _delete_empty_submissions(conn, *, uid: int) -> None:
    conn.execute("DELETE FROM submissions WHERE uid = :uid AND NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.submission = submissions.id)", {"uid": uid})


# ---------------------------------------------------------------- ids


def resolve_id(conn, table: str, prefix: str, *, uid: int) -> str:
    assert table in ("tasks", "submissions")
    noun = "task" if table == "tasks" else "submission"
    if len(prefix) < MIN_PREFIX:
        raise DbError(f"{noun} id prefix {prefix!r} is too short; give at least {MIN_PREFIX} characters")
    scope, more = _owned(uid)
    rows = [r["id"] for r in conn.execute(f"SELECT id FROM {table} WHERE id LIKE :prefix || '%'{scope}", {"prefix": prefix, **more})]
    if prefix in rows:
        return prefix
    if not rows:
        raise DbError(f"no {noun} matches {prefix!r}")
    if len(rows) > 1:
        raise DbError(f"{prefix!r} is ambiguous: " + ", ".join(sorted(rows)))
    return rows[0]


def resolve_selector(conn, selector: Selector, *, uid: int) -> Selector:
    """Check a type exists or expand a submission prefix."""
    if isinstance(selector, ByType):
        require_type(conn, selector.name, uid=uid)
        return selector
    return BySubmission(resolve_id(conn, "submissions", selector.id, uid=uid))


# ---------------------------------------------------------------- tasks


def _where(selector: Selector, states: Iterable[State] | None, uid: int) -> tuple[str, dict]:
    clauses, params = ["uid = :uid"], {"uid": uid}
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


def tasks(conn, selector: Selector, states: Iterable[State] | None = None, *, uid: int) -> list[Task]:
    where, params = _where(selector, states, uid)
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE {where} ORDER BY rowid ASC",
        params,
    )
    return [Task.from_row(r) for r in rows]


def get_task(conn, task_id: str, *, uid: int) -> Task | None:
    scope, more = _owned(uid)
    r = conn.execute(f"SELECT * FROM tasks WHERE id = :id{scope}", {"id": task_id, **more}).fetchone()
    return Task.from_row(r) if r else None


def tasks_by_rowid(conn, rowids: Iterable[int], *, uid: int) -> list[Task]:
    rowids = list(rowids)
    if not rowids:
        return []
    q, params = _in("rowid", rowids)
    return [Task.from_row(r) for r in conn.execute(f"SELECT * FROM tasks WHERE rowid IN {q} AND uid = :uid ORDER BY rowid", {**params, "uid": uid})]


def finished_tasks(conn, ids: Iterable[str], *, uid: int) -> list[Task]:
    """The given tasks that are in a terminal state, ordered by finished_at."""
    ids = list(ids)
    out: list[Task] = []
    scope, more = _owned(uid)
    for i in range(0, len(ids), 500):
        part = ids[i : i + 500]
        q, params = _in("id", part)
        out.extend(
            Task.from_row(r)
            for r in conn.execute(
                f"SELECT * FROM tasks WHERE id IN {q} AND state IN ('success','failure','cancelled'){scope}",
                {**params, **more},
            )
        )
    out.sort(key=lambda t: (t.finished_at or "", t.rowid))
    return out


def active_task_ids(conn, type_name: str, *, uid: int) -> list[str]:
    scope, more = _owned(uid)
    return [
        r["id"]
        for r in conn.execute(
            f"SELECT id FROM tasks WHERE type = :type AND state IN ('pending','in_progress'){scope} ORDER BY rowid",
            {"type": type_name, **more},
        )
    ]


def task_ids(conn, selector: Selector, *, uid: int) -> list[str]:
    where, params = _where(selector, None, uid)
    return [r["id"] for r in conn.execute(f"SELECT id FROM tasks WHERE {where} ORDER BY rowid", params)]


# ---------------------------------------------------------------- CLI mutations


def clear(conn, selector: Selector, states: Iterable[State] | None, *, uid: int) -> list[Task]:
    """Delete matching rows that are not in_progress. Returns what was deleted."""
    allowed = [s for s in State if s != State.IN_PROGRESS]
    states = [s for s in (states or allowed) if s != State.IN_PROGRESS]
    with write(conn):
        victims = tasks(conn, selector, states, uid=uid)
        if victims:
            q, params = _in("rowid", (t.rowid for t in victims))
            conn.execute(f"DELETE FROM tasks WHERE rowid IN {q} AND uid = :uid", {**params, "uid": uid})
        _delete_empty_submissions(conn, uid=uid)
    return victims


def logs_in_use(conn, paths: Iterable[str], *, uid: int) -> set[str]:
    paths = list(paths)
    if not paths:
        return set()
    q, params = _in("log", paths)
    return {r["log"] for r in conn.execute(f"SELECT log FROM tasks WHERE log IN {q} AND uid = :uid", {**params, "uid": uid})}


def resubmit_rows(conn, victims: list[Task], batch: bool, *, uid: int) -> None:
    """failure/cancelled -> pending. The caller selected the rows; the rows it
    names are only touched if they are in the state it saw and, when scoped,
    its own."""
    for t in victims:
        check_transition(t.state, State.PENDING)
    scope, more = _owned(uid)
    with write(conn):
        for t in victims:
            n = conn.execute(
                "UPDATE tasks SET state='pending', exit_code=NULL, signal=NULL, pid=NULL, started_at=NULL,"
                f" finished_at=NULL, cancel_requested=0, solo = :solo WHERE rowid = :rowid AND state = :state{scope}",
                {"solo": 0 if batch else 1, "rowid": t.rowid, "state": str(t.state), **more},
            ).rowcount
            if n != 1:
                raise DbError(f"task {t.id[:8]} changed state while resubmitting")


def resubmit(conn, selector: Selector, states: Iterable[State] | None, batch: bool, *, uid: int) -> list[Task]:
    states = list(states or [State.FAILURE, State.CANCELLED])
    victims = tasks(conn, selector, states, uid=uid)
    resubmit_rows(conn, victims, batch, uid=uid)
    return victims


def cancel_rows(conn, victims: list[Task], *, uid: int) -> tuple[list[Task], list[Task]]:
    """pending -> cancelled; in_progress -> cancel_requested. Returns (cancelled, requested).
    A row the caller names but does not own, when scoped, is left alone."""
    cancelled, requested = [], []
    ts = now()
    scope, more = _owned(uid)
    with write(conn):
        for t in victims:
            if t.state == State.PENDING:
                n = conn.execute(
                    f"UPDATE tasks SET state='cancelled', finished_at = :finished_at WHERE rowid = :rowid AND state='pending'{scope}",
                    {"finished_at": ts, "rowid": t.rowid, **more},
                ).rowcount
                if n:
                    cancelled.append(t)
            elif t.state == State.IN_PROGRESS:
                n = conn.execute(
                    f"UPDATE tasks SET cancel_requested=1 WHERE rowid = :rowid AND state='in_progress'{scope}",
                    {"rowid": t.rowid, **more},
                ).rowcount
                if n:
                    requested.append(t)
            else:
                raise DbError(f"task {t.id[:8]} is {t.state}; only pending or in_progress tasks can be cancelled")
    return cancelled, requested


def cancel(conn, selector: Selector, states: Iterable[State] | None, *, uid: int) -> tuple[list[Task], list[Task]]:
    states = list(states or [State.PENDING, State.IN_PROGRESS])
    return cancel_rows(conn, tasks(conn, selector, states, uid=uid), uid=uid)


# ---------------------------------------------------------------- daemon


def head(conn, *, uid: int) -> Task | None:
    r = conn.execute("SELECT * FROM tasks WHERE state='pending' AND uid = :uid ORDER BY priority DESC, rowid ASC LIMIT 1", {"uid": uid}).fetchone()
    return Task.from_row(r) if r else None


def head_type(conn, head_task: Task, *, uid: int) -> Type | None:
    """Find only a type owned by this daemon for its pending task."""
    if head_task.uid != uid:
        return None
    r = conn.execute("SELECT * FROM types WHERE name = :name AND uid = :uid", {"name": head_task.type, "uid": uid}).fetchone()
    return Type.from_row(r) if r else None


def batch_mates(conn, head_task: Task, limit: int | None, *, uid: int) -> list[Task]:
    """Pending tasks that may share the head's invocation (7.4): same type,
    cwd, priority and owner. One process has one identity, so a batch does."""
    if head_task.uid != uid or head_task.solo or limit == 0:
        return []
    sql = (
        "SELECT * FROM tasks WHERE state='pending' AND type = :type AND cwd = :cwd AND priority = :priority"
        " AND uid = :uid AND solo=0 AND rowid > :rowid ORDER BY rowid ASC"
    )
    params = {"type": head_task.type, "cwd": head_task.cwd, "priority": head_task.priority,
              "uid": uid, "rowid": head_task.rowid}
    if limit is not None:
        sql += " LIMIT :limit"
        params["limit"] = limit
    return [Task.from_row(r) for r in conn.execute(sql, params)]


def claim(conn, batch: list[Task], pid: int, log: str, *, uid: int) -> bool:
    """pending -> in_progress for every row of the batch. False if any row moved."""
    q, params = _in("rowid", (t.rowid for t in batch))
    with write(conn):
        n = conn.execute(
            "UPDATE tasks SET state='in_progress', pid = :pid, log = :log, started_at = :started_at"
            f" WHERE rowid IN {q} AND state='pending' AND uid = :uid",
            {"pid": pid, "log": log, "started_at": now(), **params, "uid": uid},
        ).rowcount
        if n != len(batch):
            raise _Rollback
    return True


class _Rollback(Exception):
    pass


def try_claim(conn, batch: list[Task], pid: int, log: str, *, uid: int) -> bool:
    try:
        return claim(conn, batch, pid, log, uid=uid)
    except _Rollback:
        return False


def finish(conn, outcomes: list[tuple[Task, State, int | None, int | None]], *, uid: int) -> None:
    """Write (task, new_state, exit_code, signal) for every member of a reaped batch."""
    ts = now()
    with write(conn):
        for t, state, exit_code, sig in outcomes:
            check_transition(State.IN_PROGRESS, state)
            if state == State.PENDING:
                conn.execute(
                    "UPDATE tasks SET state='pending', pid=NULL, started_at=NULL, cancel_requested=0"
                    " WHERE rowid = :rowid AND state='in_progress' AND uid = :uid",
                    {"rowid": t.rowid, "uid": uid},
                )
            else:
                conn.execute(
                    "UPDATE tasks SET state = :state, exit_code = :exit_code, signal = :signal, pid=NULL,"
                    " finished_at = :finished_at, cancel_requested=0 WHERE rowid = :rowid AND state='in_progress' AND uid = :uid",
                    {"state": str(state), "exit_code": exit_code, "signal": sig, "finished_at": ts, "rowid": t.rowid, "uid": uid},
                )


def fail_pending(conn, batch: list[Task], exit_code: int, log: str | None, *, uid: int) -> None:
    """pending -> failure directly, for a launch that never produced a process (126/127)."""
    ts = now()
    with write(conn):
        for t in batch:
            conn.execute(
                "UPDATE tasks SET state='failure', exit_code = :exit_code, signal=NULL, pid=NULL,"
                " log = COALESCE(:log, log), started_at = :ts, finished_at = :ts"
                " WHERE rowid = :rowid AND state='pending' AND uid = :uid",
                {"exit_code": exit_code, "log": log, "ts": ts, "rowid": t.rowid, "uid": uid},
            )


def cancel_requested_rowids(conn, *, uid: int) -> set[int]:
    return {r["rowid"] for r in conn.execute("SELECT rowid FROM tasks WHERE state='in_progress' AND cancel_requested=1 AND uid = :uid", {"uid": uid})}


def sweep_orphans(conn, *, uid: int) -> list[Task]:
    """in_progress -> failure with no exit code, at daemon startup."""
    ts = now()
    with write(conn):
        orphans = [Task.from_row(r) for r in conn.execute("SELECT * FROM tasks WHERE state='in_progress' AND uid = :uid", {"uid": uid})]
        conn.execute(
            "UPDATE tasks SET state='failure', exit_code=NULL, signal=NULL, pid=NULL, finished_at = :finished_at,"
            " cancel_requested=0 WHERE state='in_progress' AND uid = :uid",
            {"finished_at": ts, "uid": uid},
        )
    return orphans


__all__ = [n for n in dir() if not n.startswith("_")]
