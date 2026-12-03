"""Data-dir discovery and the permissions of what gets created."""

import os
import re
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from backlog import daemon, db, paths, runner
from backlog.model import BySubmission
from tests.conftest import make_type

UID = os.getuid()  # whose rows these tests create and read


def test_discovery_order(tmp_path, monkeypatch):
    monkeypatch.delenv("BACKLOG_HOME", raising=False)
    monkeypatch.delenv("BACKLOG_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    assert paths.data_dir() == str(tmp_path / "me" / ".backlog")  # beside ~/.ssh, not under ~/.local/share
    monkeypatch.setenv("BACKLOG_HOME", str(tmp_path / "mine"))
    assert paths.data_dir() == str(tmp_path / "mine")  # unless told otherwise
    monkeypatch.setenv("BACKLOG_DB", str(tmp_path / "elsewhere.db"))
    assert paths.db_path() == str(tmp_path / "elsewhere.db")
    assert paths.db_path("/x/y.db") == "/x/y.db"


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_private_install_is_0700(tmp_path):
    dbp = str(tmp_path / "home" / "backlog.db")
    paths.ensure_dirs(dbp, os.getuid())
    assert mode(tmp_path / "home") == 0o700
    assert mode(tmp_path / "home" / "logs") == 0o700
    assert mode(dbp) == 0o600
    db.open_db(dbp).close()
    assert mode(dbp) == 0o600


def test_log_file_is_private_even_with_a_permissive_umask(tmp_path):
    dbp = str(tmp_path / "home" / "backlog.db")
    paths.ensure_dirs(dbp, os.getuid())
    old = os.umask(0o022)
    try:
        log, path = runner.open_log(dbp, SimpleNamespace(id="task"), "pending", ["true"])
        log.close()
    finally:
        os.umask(old)
    assert mode(path) == 0o600


def test_lock_and_log_descriptors_are_close_on_exec(tmp_path):
    """The lock fd outlives every task the daemon spawns; if a task inherited
    it, the daemon's exit would not release the lock while the task lived,
    and a task could hold the queue hostage. The log fd is the task's own
    stdout and is handed over explicitly by popen; the daemon's copy must
    not leak into any other child."""
    dbp = str(tmp_path / "home" / "backlog.db")
    paths.ensure_dirs(dbp, os.getuid())
    fd = daemon.acquire_lock(paths.lock_path(dbp), os.getuid())
    try:
        assert not os.get_inheritable(fd)
    finally:
        os.close(fd)
    log, _ = runner.open_log(dbp, SimpleNamespace(id="task"), "pending", ["true"])
    with log:
        assert not os.get_inheritable(log.fileno())


def test_socket_discovery_order(tmp_path, monkeypatch):
    monkeypatch.delenv("BACKLOG_SOCKET", raising=False)
    monkeypatch.setenv("BACKLOG_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    assert paths.socket_path() == str(tmp_path / "home" / "backlogd.sock")
    monkeypatch.setenv("BACKLOG_SOCKET", "./b.sock")
    assert paths.socket_path() == "./b.sock"
    assert paths.socket_path("/x.sock") == "/x.sock"
    monkeypatch.delenv("BACKLOG_SOCKET")
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert paths.socket_path() == str(tmp_path / "home" / "backlogd.sock")


def test_socket_path_length_is_checked_before_bind():
    fits = "/" + "x" * (paths.SUN_PATH_MAX - 2)  # longest the kernel accepts
    assert paths.socket_path_problem(fits) is None
    assert paths.socket_path_problem("b.sock") is None  # relative paths count as spelled
    problem = paths.socket_path_problem(fits + "y")
    assert "BACKLOG_SOCKET" in problem and str(paths.SUN_PATH_MAX - 1) in problem
    assert "é".encode() != b"e" and paths.socket_path_problem("/" + "é" * (paths.SUN_PATH_MAX // 2))  # bytes, not characters


def test_ensure_dirs_rejects_public_directory_without_changing_it(tmp_path):
    root = tmp_path / "odd"
    root.mkdir()
    os.chmod(root, 0o755)
    with pytest.raises(PermissionError, match="mode 0700"):
        paths.ensure_dirs(str(root / "backlog.db"), os.getuid())
    assert mode(root) == 0o755


def test_ensure_dirs_rejects_private_directory_under_writable_parent(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    private = shared / "private"
    private.mkdir(mode=0o700)
    os.chmod(private, 0o700)
    with pytest.raises(PermissionError, match=f"untrusted parent .*: mode 0777 lets anyone write it"):
        paths.ensure_dirs(str(private / "backlog.db"), os.getuid())


def test_ensure_dirs_rejects_symlink_component_under_writable_parent(tmp_path):
    """The resolved tree is private, but a component of the spelled path is a
    symlink in a directory anyone can write. Whoever repoints the link chooses
    the daemon's state directory, so the spelled path's parents count too."""
    real = tmp_path / "real" / "state"
    real.mkdir(parents=True, mode=0o700)
    os.chmod(real.parent, 0o700)
    os.chmod(real, 0o700)
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    (shared / "link").symlink_to(tmp_path / "real")
    with pytest.raises(PermissionError, match="untrusted parent"):
        paths.ensure_dirs(str(shared / "link" / "state" / "backlog.db"), os.getuid())


def st(mode, uid, kind=stat.S_IFDIR):
    """A stat result with only what ancestor_refusal reads filled in."""
    return os.stat_result((kind | mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))


def test_ancestor_trusted_when_root_or_ours_and_not_writable_by_others():
    assert paths.ancestor_refusal(st(0o755, 0), st(0o755, 0), 1000) is None  # /, /home
    assert paths.ancestor_refusal(st(0o700, 1000), st(0o700, 1000), 1000) is None  # ~
    assert paths.ancestor_refusal(st(0o1777, 0), st(0o1777, 0), 1000) is None  # /tmp: sticky and root's
    link, target = st(0o777, 1000, stat.S_IFLNK), st(0o700, 1000)
    assert paths.ancestor_refusal(link, target, 1000) is None  # our own symlink into our own tree


def test_ancestor_refused_when_a_stranger_owns_the_entry():
    """Sticky /tmp protects an entry from strangers, but its own owner can
    remove and replace it, so a stranger's symlink there is theirs to repoint."""
    link, target = st(0o777, 1001, stat.S_IFLNK), st(0o700, 1000)
    assert "owned by uid 1001" in paths.ancestor_refusal(link, target, 1000)


def test_ancestor_refused_when_a_stranger_owns_the_directory_even_read_only():
    """The owner can chmod it back to writable whenever they like."""
    assert "owned by uid 1001" in paths.ancestor_refusal(st(0o755, 1001), st(0o755, 1001), 1000)
    # our link, but it resolves into a stranger's directory
    link, target = st(0o777, 1000, stat.S_IFLNK), st(0o755, 1001)
    assert "resolves to a directory owned by uid 1001" in paths.ancestor_refusal(link, target, 1000)


def test_ancestor_refused_when_writable_by_others_unless_sticky():
    assert "mode 0777 lets anyone write it: chmod o-w" in paths.ancestor_refusal(st(0o777, 0), st(0o777, 0), 1000)
    # Ubuntu's private-group umask: group-writable counts, and the message says which group and what to run
    assert "mode 0775 lets group {group} (gid 0) write it: chmod g-w" in paths.ancestor_refusal(st(0o775, 1000), st(0o775, 1000), 1000)
    assert paths.ancestor_refusal(st(0o1777, 1000), st(0o1777, 1000), 1000) is None
    assert "not a directory" in paths.ancestor_refusal(st(0o600, 1000, stat.S_IFREG), st(0o600, 1000, stat.S_IFREG), 1000)


def test_own_symlink_in_a_sticky_directory_is_accepted(tmp_path):
    """The real-filesystem half of the pure tests above: a layout like a
    symlink of ours in /tmp pointing into our own private tree passes."""
    target = tmp_path / "target" / "state"
    target.mkdir(parents=True, mode=0o700)
    os.chmod(target.parent, 0o700)
    os.chmod(target, 0o700)
    sticky = tmp_path / "sticky"
    sticky.mkdir()
    os.chmod(sticky, 0o1777)
    (sticky / "link").symlink_to(tmp_path / "target", target_is_directory=True)
    paths.require_private_dir(str(sticky / "link" / "state"), os.getuid())


@pytest.mark.parametrize("filename", ["backlog.db", "backlog.db.lock", "backlog.db-wal", "backlog.db-shm", "backlog.db-journal"])
def test_ensure_dirs_rejects_public_state_file(tmp_path, filename):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    path = root / filename
    path.touch(mode=0o666)
    os.chmod(path, 0o644)
    with pytest.raises(PermissionError, match="mode 0600"):
        paths.ensure_dirs(str(root / "backlog.db"), os.getuid())


def test_ensure_dirs_rejects_symlinks(tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    (root / "backlog.db").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(PermissionError, match="regular file"):
        paths.ensure_dirs(str(root / "backlog.db"), os.getuid())
    (root / "backlog.db").unlink()
    (root / "logs").rmdir()
    (root / "logs").symlink_to(tmp_path)
    with pytest.raises(PermissionError, match="directory"):
        paths.ensure_dirs(str(root / "backlog.db"), os.getuid())


def _old_schema(version):
    """Reconstruct the old name-only type key for migration fixtures."""
    sql = db.SCHEMA.replace("name         TEXT    NOT NULL,", "name         TEXT PRIMARY KEY,")
    sql = sql.replace("created_at   TEXT    NOT NULL,\n    PRIMARY KEY (uid, name)", "created_at   TEXT    NOT NULL")
    sql = sql.replace("type         TEXT NOT NULL,", "type         TEXT NOT NULL REFERENCES types(name),")
    sql = sql.replace("type             TEXT    NOT NULL,", "type             TEXT    NOT NULL REFERENCES types(name),")
    if version == 1:
        sql = re.sub(r"^\s+(uid|user)\s.*\n", "", sql, flags=re.M)
    return sql


def test_schema_v1_migrates_to_current(tmp_path):
    dbp = str(tmp_path / "old.db")
    c = sqlite3.connect(dbp)
    v1 = _old_schema(1)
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
    # rows from before owners existed have no owner, and so belong to nobody:
    # Legacy rows remain untouched and invisible to every known user.
    assert tuple(conn.execute("SELECT uid, user FROM submissions WHERE id='s'").fetchone()) == (-1, "")
    assert db.get_task(conn, "k", uid=UID) is None
    assert db.head(conn, uid=UID) is None
    assert conn.execute("SELECT uid FROM tasks WHERE id='k'").fetchone()[0] == -1
    conn.close()


def test_schema_v3_migrates_type_names_without_changing_jobs(tmp_path):
    dbp = str(tmp_path / "old-v3.db")
    c = sqlite3.connect(dbp)
    c.executescript(_old_schema(3))
    c.execute("INSERT INTO meta VALUES ('schema_version', '3')")
    c.execute(
        "INSERT INTO types (name, requirements, script, arity, priority, max_args, fill, venv, uid, created_at)"
        " VALUES ('t', 'type=cpu', '[\"true\"]', 1, 2, 1, 0, NULL, 101, 'now')"
    )
    c.execute("INSERT INTO submissions (id, type, cwd, uid, user, created_at) VALUES ('s', 't', '/', 101, 'a', 'now')")
    c.execute(
        "INSERT INTO tasks (rowid, id, submission, type, args, cwd, state, priority, uid, submitted_at)"
        " VALUES (42, 'k', 's', 't', '[\"a\"]', '/', 'pending', 2, 101, 'now')"
    )
    c.commit()
    c.close()

    conn = db.open_db(dbp)
    assert db.get_type(conn, "t", uid=101).priority == 2
    assert db.get_task(conn, "k", uid=101).rowid == 42
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.put_type(conn, make_type("t", priority=5), False, uid=202) is False
    assert db.get_type(conn, "t", uid=101).priority == 2
    assert db.get_type(conn, "t", uid=202).priority == 5
    new_sid = db.create_submission(conn, make_type("t"), "/", [["b"]], uid=202)
    assert db.tasks(conn, BySubmission(new_sid), uid=202)[0].rowid == 43
    assert db.head(conn, uid=101).id == "k"
    assert db.head(conn, uid=202).uid == 202
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
