"""Data-dir discovery and the permissions of what gets created."""

import os
import re
import sqlite3
import stat

from backlog import db, paths


def test_discovery_order(tmp_path, monkeypatch):
    monkeypatch.delenv("BACKLOG_HOME", raising=False)
    monkeypatch.delenv("BACKLOG_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(paths, "SYSTEM_DIR", str(tmp_path / "system"))
    assert paths.data_dir() == str(tmp_path / "xdg" / "backlog")  # no system install: per user
    (tmp_path / "system").mkdir()
    assert paths.data_dir() == str(tmp_path / "system")  # a system install wins...
    monkeypatch.setenv("BACKLOG_HOME", str(tmp_path / "mine"))
    assert paths.data_dir() == str(tmp_path / "mine")  # ...unless asked for a private queue
    monkeypatch.setenv("BACKLOG_DB", str(tmp_path / "elsewhere.db"))
    assert paths.db_path() == str(tmp_path / "elsewhere.db")
    assert paths.db_path("/x/y.db") == "/x/y.db"


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_private_install_is_0700(tmp_path):
    dbp = str(tmp_path / "home" / "backlog.db")
    paths.ensure_dirs(dbp)
    assert mode(tmp_path / "home") == 0o700
    assert mode(tmp_path / "home" / "logs") == 0o700
    assert mode(dbp) == 0o600
    db.open_db(dbp).close()
    assert mode(dbp) == 0o600


def test_socket_discovery_order(tmp_path, monkeypatch):
    monkeypatch.delenv("BACKLOG_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(paths, "SYSTEM_SOCKET", str(tmp_path / "sys" / "backlogd.sock"))
    assert paths.socket_path() == str(tmp_path / "run" / "backlogd.sock")
    (tmp_path / "sys").mkdir()
    assert paths.socket_path() == str(tmp_path / "sys" / "backlogd.sock")
    monkeypatch.setenv("BACKLOG_SOCKET", "./b.sock")
    assert paths.socket_path() == "./b.sock"
    assert paths.socket_path("/x.sock") == "/x.sock"
    monkeypatch.delenv("BACKLOG_SOCKET")
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    (tmp_path / "sys").rmdir()
    assert paths.socket_path() == f"/tmp/backlogd-{os.getuid()}.sock"


def test_ensure_dirs_leaves_existing_modes_alone(tmp_path):
    root = tmp_path / "odd"
    root.mkdir()
    os.chmod(root, 0o755)
    paths.ensure_dirs(str(root / "backlog.db"))
    assert mode(root) == 0o755


def test_schema_v1_migrates_to_current(tmp_path):
    dbp = str(tmp_path / "old.db")
    c = sqlite3.connect(dbp)
    v1 = re.sub(r"^\s+(uid|user)\s.*\n", "", db.SCHEMA, flags=re.M)  # no owner columns anywhere
    assert "uid" not in v1 and "user" not in v1
    c.executescript(v1)
    c.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    c.execute("INSERT INTO types VALUES ('t', 'type=cpu', '[\"true\"]', 1, 0, 1, 0, NULL, 'now')")
    c.execute("INSERT INTO submissions (id, type, cwd, created_at) VALUES ('s', 't', '/', 'now')")
    c.execute(
        "INSERT INTO tasks (id, submission, type, args, cwd, state, priority, submitted_at)"
        " VALUES ('k', 's', 't', '[\"a\"]', '/', 'pending', 0, 'now')"
    )
    c.commit()
    c.close()
    conn = db.open_db(dbp)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == str(db.SCHEMA_VERSION)
    assert (db.get_submission(conn, "s").uid, db.get_submission(conn, "s").user) == (-1, "")
    # rows from before owners existed have no owner, and so belong to nobody
    assert db.get_type(conn, "t").uid == -1 and db.get_task(conn, "k").uid == -1
    conn.close()
