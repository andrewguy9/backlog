"""Where backlog keeps its state (PLAN section 3)."""

from __future__ import annotations

import os
import stat
import sys

# A machine-wide install (INSTALL.md, "Linux system service") lives here. Its
# presence is what selects it; every user and service on the box then shares
# one queue, which is the point: priority is scheduled across all of them.
SYSTEM_DIR = "/var/lib/backlog" if sys.platform != "darwin" else "/usr/local/var/backlog"


def data_dir() -> str:
    home = os.environ.get("BACKLOG_HOME")
    if home:
        return home
    if os.path.isdir(SYSTEM_DIR):
        return SYSTEM_DIR
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(xdg, "backlog")


def db_path(override: str | None = None) -> str:
    return os.path.abspath(override or os.environ.get("BACKLOG_DB") or os.path.join(data_dir(), "backlog.db"))


def lock_path(db: str) -> str:
    return db + ".lock"


def logs_dir(db: str) -> str:
    return os.path.join(os.path.dirname(db), "logs")


def log_path(db: str, head_id: str, pid: int | str) -> str:
    return os.path.join(logs_dir(db), f"{head_id}.{pid}.log")


def shared(directory: str) -> bool:
    """A group-writable data directory is one several accounts submit to."""
    try:
        return bool(os.stat(directory).st_mode & stat.S_IWGRP)
    except FileNotFoundError:
        return False


def ensure_dirs(db: str) -> None:
    """Create the data dir, logs dir and an empty database file.

    A private install gets 0700 directories and a 0600 database. In a shared
    directory (group-writable, set up by the installer) new things are
    group-writable too, so whichever account touches them first does not lock
    the others out. sqlite gives its -wal and -shm files the database's mode.
    """
    root = os.path.dirname(db)
    group = shared(root)
    dmode, fmode = (0o2770, 0o660) if group else (0o700, 0o600)
    for d in (root, logs_dir(db)):
        if not os.path.isdir(d):
            os.makedirs(d, mode=dmode, exist_ok=True)
            os.chmod(d, dmode)
    if not os.path.exists(db):
        fd = os.open(db, os.O_CREAT | os.O_RDWR, fmode)
        os.fchmod(fd, fmode)
        os.close(fd)
