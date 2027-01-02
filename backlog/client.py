"""The CLI's end of the socket: a `store.Store` over RPC (PLAN 8.0)."""

from __future__ import annotations

import math
import socket
import time
from typing import Any

from backlog import db, protocol, store
from backlog.model import IllegalTransition

_ERRORS = {"DbError": db.DbError, "SchemaTooNew": db.SchemaTooNew, "IllegalTransition": IllegalTransition}


class DaemonNotRunning(Exception):
    pass


class ServerError(Exception):
    pass


class Client:
    def __init__(self, path: str, *, timeout: float | None = None) -> None:
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("RPC timeout must be positive")
        self.path = path
        self.timeout = timeout
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        try:
            self.sock.connect(path)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            self.sock.close()
            raise DaemonNotRunning(f"backlogd is not running (no daemon at {path})") from exc
        except PermissionError as exc:
            self.sock.close()
            raise DaemonNotRunning(f"cannot connect to backlogd at {path}: permission denied") from exc
        except OSError:
            self.sock.close()
            raise
        self.buffer = bytearray()
        self.rid = 0

    def close(self) -> None:
        self.sock.close()

    def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.rid += 1
        deadline = None if self.timeout is None else time.monotonic()+self.timeout
        def remaining():
            if deadline is not None:
                left = deadline-time.monotonic()
                if left <= 0:
                    raise TimeoutError("backlogd request timed out")
                self.sock.settimeout(left)
        try:
            request = protocol.request(self.rid, method, list(args), kwargs)
            if len(request) > protocol.MAX_MESSAGE:
                raise ValueError("backlogd request exceeds message limit")
            remaining()
            self.sock.sendall(request)
            while b"\n" not in self.buffer:
                remaining()
                data = self.sock.recv(min(65536, protocol.MAX_MESSAGE+1-len(self.buffer)))
                if not data:
                    raise DaemonNotRunning("backlogd closed the connection")
                self.buffer.extend(data)
                if len(self.buffer) > protocol.MAX_MESSAGE:
                    raise ValueError("backlogd response exceeds message limit")
            line, _, rest = self.buffer.partition(b"\n")
            self.buffer = bytearray(rest)
        except (OSError, ValueError, DaemonNotRunning):
            self.close()  # a timed-out stream must never be reused
            raise
        resp = protocol.loads(line)
        if not isinstance(resp, dict):
            self.close()
            raise ValueError("backlogd response must be an object")
        if resp.get("id") != self.rid:
            self.close()
            raise ValueError("backlogd response ID does not match request")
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
