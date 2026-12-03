import os
import threading

import pytest

from backlog import db as dbmod
from backlog import server, store
from backlog.model import Type, now


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKLOG_HOME", str(tmp_path))
    monkeypatch.delenv("BACKLOG_DB", raising=False)
    return tmp_path


@pytest.fixture
def dbpath(home):
    from backlog import paths

    p = paths.db_path()
    paths.ensure_dirs(p, os.getuid())
    return p


@pytest.fixture
def conn(dbpath):
    c = dbmod.open_db(dbpath)
    yield c
    c.close()


def make_type(name="t", script=("echo", "{}"), arity=1, max_args=None, fill=False, priority=0,
              requirements="type=cpu", venv=None, uid=-1) -> Type:
    return Type(name=name, requirements=requirements, script=list(script), arity=arity, priority=priority,
                max_args=max_args if max_args is not None else arity, fill=fill, venv=venv, created_at=now(), uid=uid)


@pytest.fixture
def served(conn, dbpath, tmp_path, monkeypatch):
    """A real backlogd socket server (no scheduler) for CLI tests. The socket
    path is relative because AF_UNIX paths are short and tmp_path is not."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BACKLOG_SOCKET", "b.sock")
    local = store.LocalStore(conn, dbpath, os.getuid())
    listener = server.Listener(server.Server(local), "b.sock")
    stop = threading.Event()
    thread = threading.Thread(target=server.serve, args=(listener, stop), daemon=True)
    thread.start()
    yield local
    stop.set()
    thread.join(timeout=5)
    listener.close()


@pytest.fixture
def no_constraint_check(monkeypatch):
    """Skip reserved's parser so tests do not depend on its grammar."""
    from backlog import constraints

    monkeypatch.setattr(constraints, "parse", lambda spec: [spec])
