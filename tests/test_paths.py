"""Data-dir discovery and the permissions of what gets created."""

import os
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


def test_shared_install_stays_group_writable(tmp_path):
    root = tmp_path / "shared"
    root.mkdir(mode=0o2770)
    os.chmod(root, 0o2770)  # mkdir honours umask; the installer uses install -m
    dbp = str(root / "backlog.db")
    paths.ensure_dirs(dbp)
    assert mode(root / "logs") == 0o2770
    assert mode(dbp) == 0o660
    conn = db.open_db(dbp)
    conn.execute("INSERT INTO meta VALUES ('x', 'y')")
    conn.close()
    # sqlite copies the database's mode onto its -wal file, so group members can write too
    for sidecar in ("backlog.db-wal", "backlog.db-shm"):
        if os.path.exists(root / sidecar):
            assert mode(root / sidecar) & stat.S_IWGRP


def test_ensure_dirs_leaves_existing_modes_alone(tmp_path):
    root = tmp_path / "odd"
    root.mkdir()
    os.chmod(root, 0o755)
    paths.ensure_dirs(str(root / "backlog.db"))
    assert mode(root) == 0o755


def test_schema_v1_migrates_to_current(tmp_path):
    dbp = str(tmp_path / "old.db")
    c = sqlite3.connect(dbp)
    v1 = db.SCHEMA.replace("    user         TEXT NOT NULL DEFAULT '',\n", "")
    assert "user" not in v1
    c.executescript(v1)
    c.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    c.execute("INSERT INTO types VALUES ('t', 'type=cpu', '[\"true\"]', 1, 0, 1, 0, NULL, 'now')")
    c.execute("INSERT INTO submissions (id, type, cwd, created_at) VALUES ('s', 't', '/', 'now')")
    c.commit()
    c.close()
    conn = db.open_db(dbp)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == str(db.SCHEMA_VERSION)
    assert db.get_submission(conn, "s").user == ""
    conn.close()
