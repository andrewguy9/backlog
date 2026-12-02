"""The daemon's end of the socket (PLAN 8.0).

`Server.handle` is one request in, one response out, with the caller's uid
supplied by whoever accepted the connection. `Listener` owns the listening
socket and the per-connection buffers for the shell's select loop; `serve`
runs a Listener on its own for tests.
"""

from __future__ import annotations

import os
import select
import socket
import stat
from typing import Any

from backlog import protocol, store


class Server:
    def __init__(self, local: store.LocalStore) -> None:
        self.local = local

    def handle(self, line: bytes, uid: int) -> bytes:
        rid: Any = None
        try:
            req = protocol.loads(line)
            rid = req.get("id")
            method = req["method"]
            if method not in store.METHODS:
                raise AttributeError(f"unknown method {method!r}")
            fn = getattr(self.local.as_user(uid), method)
            return protocol.response(rid, fn(*req.get("args", []), **req.get("kwargs", {})))
        except Exception as exc:  # noqa: BLE001 - every failure is reported to the caller
            return protocol.error(rid, exc)


class Listener:
    """Non-blocking accept/read/respond, driven by an external select loop."""

    def __init__(self, server: Server, path: str, mode: int = 0o600) -> None:
        self.server = server
        self.path = path
        if os.path.lexists(path):
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise OSError(f"{path} exists and is not a socket")
            os.unlink(path)  # ours: the lock guarantees no other backlogd is alive
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        os.chmod(path, mode)
        self.sock.listen(64)
        self.sock.setblocking(False)
        self.clients: dict[int, tuple[socket.socket, bytearray, int]] = {}  # fd -> (sock, inbuf, uid)

    def fds(self) -> list[int]:
        return [self.sock.fileno(), *self.clients]

    def service(self, ready: list[int]) -> None:
        for fd in ready:
            if fd == self.sock.fileno():
                self._accept()
            elif fd in self.clients:
                self._read(fd)

    def _accept(self) -> None:
        try:
            c, _ = self.sock.accept()
        except (BlockingIOError, OSError):
            return
        try:
            uid = protocol.peer_uid(c)
        except OSError:
            c.close()
            return
        # Single-user policy: accept only callers with our execution UID.
        if uid != os.geteuid():
            c.close()
            return
        c.setblocking(False)
        self.clients[c.fileno()] = (c, bytearray(), uid)

    def _read(self, fd: int) -> None:
        c, buf, uid = self.clients[fd]
        try:
            data = c.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._drop(fd)
            return
        buf += data
        while b"\n" in buf:
            line, _, rest = bytes(buf).partition(b"\n")
            del buf[: len(line) + 1]
            if not line.strip():
                continue
            try:
                c.sendall(self.server.handle(line, uid))
            except OSError:
                self._drop(fd)
                return

    def _drop(self, fd: int) -> None:
        c, _, _ = self.clients.pop(fd)
        c.close()

    def close(self) -> None:
        for fd in list(self.clients):
            self._drop(fd)
        self.sock.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


def serve(listener: Listener, stop) -> None:
    """Blocking loop for tests: run until `stop.is_set()`."""
    while not stop.is_set():
        ready, _, _ = select.select(listener.fds(), [], [], 0.05)
        listener.service(ready)
