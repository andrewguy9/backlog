"""Where backlog keeps its state (PLAN section 3)."""

from __future__ import annotations

import os


def data_dir() -> str:
    home = os.environ.get("BACKLOG_HOME")
    if home:
        return home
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


def ensure_dirs(db: str) -> None:
    for d in (os.path.dirname(db), logs_dir(db)):
        os.makedirs(d, mode=0o700, exist_ok=True)
