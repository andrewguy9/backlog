"""The CLI's end of the socket: a `store.Store` over RPC (PLAN 8.0)."""

from __future__ import annotations

import socket
from typing import Any

from backlog import db, paths, policy, protocol, store
from backlog.model import IllegalTransition

_ERRORS = {"DbError": db.DbError, "SchemaTooNew": db.SchemaTooNew, "IllegalTransition": IllegalTransition}


class DaemonNotRunning(Exception):
    pass


class ServerError(Exception):
    pass


class Client:
    def __init__(self, path: str) -> None:
        self.path = path
        problem = paths.socket_path_problem(path)
        if problem:
            raise DaemonNotRunning(problem)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.connect(path)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            self.sock.close()
            raise DaemonNotRunning(f"backlogd is not running (no daemon at {path})") from exc
        except PermissionError as exc:
            self.sock.close()
            raise DaemonNotRunning(f"cannot connect to backlogd at {path}: permission denied") from exc
        try:
            uid = protocol.peer_uid(self.sock)
        except OSError as exc:
            self.sock.close()
            raise DaemonNotRunning(f"cannot identify backlogd at {path}: {exc}") from exc
        refusal = policy.server_refusal(uid, policy.daemon_uid())
        if refusal:
            self.sock.close()
            raise DaemonNotRunning(f"{refusal} (at {path})")
        self.rfile = self.sock.makefile("rb")
        self.rid = 0

    def close(self) -> None:
        self.rfile.close()
        self.sock.close()

    def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.rid += 1
        self.sock.sendall(protocol.request(self.rid, method, list(args), kwargs))
        line = self.rfile.readline()
        if not line:
            raise DaemonNotRunning("backlogd closed the connection")
        resp = protocol.loads(line)
        if "error" in resp:
            err = resp["error"]
            raise _ERRORS.get(err["type"], ServerError)(err["message"])
        return resp["result"]

    def __getattr__(self, name: str):
        if name not in store.METHODS:
            raise AttributeError(name)
        return lambda *a, **kw: self.call(name, *a, **kw)

    # tuples come back as lists; give the two pair-returning methods their shape
    def cancel_rows(self, victims):
        a, b = self.call("cancel_rows", victims)
        return a, b

    def cancel(self, selector, states):
        a, b = self.call("cancel", selector, states)
        return a, b
