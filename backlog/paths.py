"""Where backlog keeps its state and its socket (PLAN section 3).

One daemon per user. Its default socket and database live in the same private
data directory, `~/.backlog`; a CLI and daemon with the same environment agree
on the path.

Why directly under the home directory and not `$XDG_DATA_HOME`: the contents
of this directory get executed, so the directory has the same requirements as
`~/.ssh` and lives where `~/.ssh` lives. Every ancestor must be unwritable by
anyone else (see `ancestor_refusal`). Distributions keep the home directory
that way because sshd refuses to work otherwise, and nobody keeps
`~/.local/share` that way: on Ubuntu and Debian the per-user umask of 002
makes it group-writable, so the XDG default would be refused on the most
common hosts.
"""

from __future__ import annotations

import grp
import os
import stat
import sys


def data_dir() -> str:
    """The daemon's private directory: database, lock, logs, socket."""
    return os.environ.get("BACKLOG_HOME") or os.path.expanduser("~/.backlog")


def db_path(override: str | None = None) -> str:
    return os.path.abspath(override or os.environ.get("BACKLOG_DB") or os.path.join(data_dir(), "backlog.db"))


def lock_path(db: str) -> str:
    return db + ".lock"


def logs_dir(db: str) -> str:
    return os.path.join(os.path.dirname(db), "logs")


def log_path(db: str, head_id: str, pid: int | str) -> str:
    return os.path.join(logs_dir(db), f"{head_id}.{pid}.log")


def socket_path(override: str | None = None) -> str:
    """The explicit path, BACKLOG_SOCKET, or our private data directory."""
    if override:
        return override
    env = os.environ.get("BACKLOG_SOCKET")
    if env:
        return env
    return os.path.join(os.path.abspath(data_dir()), "backlogd.sock")


# sizeof(sockaddr_un.sun_path), NUL included: 104 on macOS and the BSDs, 108 on Linux.
SUN_PATH_MAX = 104 if sys.platform == "darwin" or "bsd" in sys.platform else 108


def socket_path_problem(path: str) -> str | None:
    """Why `path` cannot be bound or connected as a Unix socket, or None.

    The kernel's address structure holds SUN_PATH_MAX bytes including the
    terminator, and bind() fails past that with an error that names no
    remedy. Since the default socket now lives under the data directory,
    its length follows the home directory's, which the user did not choose.
    Say what is wrong and what to do about it before touching the socket.
    """
    n = len(os.fsencode(path))
    if n >= SUN_PATH_MAX:
        return (f"socket path is {n} bytes; this system allows {SUN_PATH_MAX - 1}: "
                f"set BACKLOG_SOCKET (or --listen / --socket) to a shorter path ({path})")
    return None


def require_private_dir(path: str, uid: int) -> None:
    """Create a private directory for `uid` or reject one we cannot trust."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)  # do not follow a directory symlink
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise PermissionError(f"{path} must be a directory owned by uid {uid} with mode 0700 (or stricter)")
    for parent in _ancestors(path):
        target = os.stat(parent)
        refusal = ancestor_refusal(os.lstat(parent), target, uid)
        if refusal:
            raise PermissionError(f"{path} has an untrusted parent {parent}: {refusal.format(group=_groupname(target.st_gid))}")


def _groupname(gid: int) -> str:
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def ancestor_refusal(entry: os.stat_result, target: os.stat_result, uid: int) -> str | None:
    """Why a component on the way to a private path cannot be trusted, or None.

    `entry` is the component as named (lstat: the symlink itself, if it is
    one) and `target` is what it resolves to (stat). The rule is the one
    sshd applies under StrictModes: every component belongs to root or to the
    user, and no directory on the way is writable by anyone else.

    - Ownership of the entry: a symlink's owner can remove and replace it
      even in a sticky directory, so the link itself must be ours or root's.
    - Ownership of the directory: its owner can change its mode at will and
      then replace entries, so a stranger's directory is unsafe whatever its
      mode says right now.
    - Mode of the directory: anyone who can write it can rename our child
      away and put theirs in its place. A sticky directory such as /tmp is
      the exception, since there only an entry's owner may remove it, and
      the owner check above has already made sure that is us or root.

    Pure so that it is tested with hand-made stat results: a test cannot
    create a file another uid owns without being root.
    """
    if entry.st_uid not in (0, uid):
        return f"owned by uid {entry.st_uid}, not root or uid {uid}"
    if not stat.S_ISDIR(target.st_mode):
        return "not a directory"
    if target.st_uid not in (0, uid):
        return f"resolves to a directory owned by uid {target.st_uid}, not root or uid {uid}"
    if target.st_mode & 0o022 and not target.st_mode & stat.S_ISVTX:
        mode = stat.S_IMODE(target.st_mode)
        if mode & 0o002:
            return f"mode {mode:04o} lets anyone write it: chmod o-w it, or set BACKLOG_HOME to a directory under private parents"
        # The caller fills in {group}; this function stays free of lookups.
        return (f"mode {mode:04o} lets group {{group}} (gid {target.st_gid}) write it: chmod g-w it, "
                "or set BACKLOG_HOME to a directory under private parents")
    return None


def _ancestors(path: str) -> list[str]:
    """Every directory whose contents decide what `path` names, nearest first.

    That is each lexical ancestor, as the path is spelled, and each ancestor of
    the resolved path. They differ when a component is a symlink: whoever can
    write the directory holding the link can repoint it, so the directories
    above the link matter as much as the directories above its target. A list,
    so the first refusal a bad path gets is the same every time.
    """
    out: list[str] = []
    for start in (os.path.abspath(path), os.path.realpath(path)):
        parent = os.path.dirname(start)
        while parent not in out:
            out.append(parent)
            parent = os.path.dirname(parent)
    return out


def require_private_file(path: str, uid: int) -> None:
    """Existing SQLite and lock files may not be shared, symlinks or anyone else's."""
    if not os.path.lexists(path):
        return
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise PermissionError(f"{path} must be a regular file owned by uid {uid} with mode 0600 (or stricter)")


def ensure_dirs(db: str, uid: int) -> None:
    """Create `uid`'s private state, rejecting insecure existing files and directories.

    `uid` is who the caller is, as `policy.daemon_uid()` reports it; this
    module only compares, it never asks."""
    for d in (os.path.dirname(db), logs_dir(db)):
        require_private_dir(d, uid)
    for path in (db, lock_path(db), db + "-wal", db + "-shm", db + "-journal"):
        require_private_file(path, uid)
    if not os.path.lexists(db):
        try:
            fd = os.open(db, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            require_private_file(db, uid)
        else:
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
