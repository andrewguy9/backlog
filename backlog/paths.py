"""Where backlog keeps its state and its socket (PLAN section 3)."""

from __future__ import annotations

import os
import sys

# A machine-wide install (INSTALL.md, "Linux system service") lives here. Its
# presence is what selects it, so every user and service on the box shares one
# queue and priority is scheduled across all of them.
SYSTEM_DIR = "/var/lib/backlog" if sys.platform != "darwin" else "/usr/local/var/backlog"
SYSTEM_SOCKET = "/run/backlog/backlogd.sock" if sys.platform != "darwin" else "/usr/local/var/run/backlogd.sock"


def data_dir() -> str:
    """The daemon's private directory: database, lock, logs."""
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


def log_path(db: str, head_id: str, run_id: int | str) -> str:
    """A run's stable path. Legacy pid-named files keep the same shape."""
    return os.path.join(logs_dir(db), f"{head_id}.{run_id}.log")


def socket_path(override: str | None = None) -> str:
    """Where the CLI finds backlogd and where backlogd listens.

    Explicit, else BACKLOG_SOCKET, else the machine-wide socket if a
    machine-wide install exists, else the per-user runtime directory, else the
    per-user /tmp name macOS and headless sessions fall back to. Same order as
    the data dir, so a CLI and a daemon with the same environment agree.
    """
    if override:
        return override
    env = os.environ.get("BACKLOG_SOCKET")
    if env:
        return env
    if os.path.isdir(os.path.dirname(SYSTEM_SOCKET)):
        return SYSTEM_SOCKET
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return os.path.join(runtime, "backlogd.sock")
    return f"/tmp/backlogd-{os.getuid()}.sock"


def ensure_dirs(db: str) -> None:
    """The data dir and logs dir, private to the daemon. Existing modes are kept."""
    for d in (os.path.dirname(db), logs_dir(db)):
        if not os.path.isdir(d):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
    if not os.path.exists(db):
        fd = os.open(db, os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
