import contextlib
import os
import subprocess
import threading

import pytest

from backlog import db as dbmod
from backlog.model import Type, now


class FakeRefused(Exception):
    pass


class FakeGone(Exception):
    pass


class FakeExpired(Exception):
    pass


class _Lease:
    def __init__(self, backend, label):
        self.backend = backend
        self.label = label

    def popen(self, args, *, env, **kwargs):
        p = subprocess.Popen(args, env=env, **kwargs)
        self.backend.launched.append((self.label, list(args)))
        return p


class _Sentinel:
    def __init__(self, backend):
        self.backend = backend

    def check(self):
        if self.backend.expired:
            raise FakeExpired("daemon restarted")


class FakeBackend:
    """Stands in for the reserved SDK. `refuse` is how many reserve calls to
    refuse before granting; `gone` makes every reserve fatal."""

    Refused = FakeRefused
    Gone = FakeGone
    Expired = FakeExpired

    def __init__(self):
        self.launched: list[tuple[str, list[str]]] = []
        self.refuse = 0
        self.gone = False
        self.expired = False
        self.reserve_calls = 0

    @contextlib.contextmanager
    def reserve(self, label, requirements):
        self.reserve_calls += 1
        if self.gone:
            raise FakeGone("socket missing")
        if self.refuse > 0:
            self.refuse -= 1
            raise FakeRefused("no device fits")
        yield _Lease(self, label)

    @contextlib.contextmanager
    def sentinel(self):
        yield _Sentinel(self)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKLOG_HOME", str(tmp_path))
    monkeypatch.delenv("BACKLOG_DB", raising=False)
    return tmp_path


@pytest.fixture
def dbpath(home):
    from backlog import paths

    p = paths.db_path()
    paths.ensure_dirs(p)
    return p


@pytest.fixture
def conn(dbpath):
    c = dbmod.open_db(dbpath)
    yield c
    c.close()


def make_type(name="t", script=("echo", "{}"), arity=1, max_args=None, fill=False, priority=0,
              requirements="type=cpu", venv=None) -> Type:
    return Type(name=name, requirements=requirements, script=list(script), arity=arity, priority=priority,
                max_args=max_args if max_args is not None else arity, fill=fill, venv=venv, created_at=now())


@pytest.fixture
def backend():
    return FakeBackend()


@pytest.fixture
def no_constraint_check(monkeypatch):
    """Skip reserved's parser so tests do not depend on its grammar."""
    from backlog import constraints

    monkeypatch.setattr(constraints, "parse", lambda spec: [spec])
