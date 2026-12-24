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
from dataclasses import dataclass, field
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
            reply = protocol.response(rid, fn(*req.get("args", []), **req.get("kwargs", {})))
            if len(reply) > protocol.MAX_MESSAGE:
                raise ValueError("response exceeds message limit")
            return reply
        except Exception as exc:  # noqa: BLE001 - every failure is reported to the caller
            return protocol.error(rid, exc)


@dataclass
class Peer:
    sock: socket.socket
    uid: int
    incoming: bytearray = field(default_factory=bytearray)
    outgoing: bytearray = field(default_factory=bytearray)


class Listener:
    """Non-blocking accept/read/respond, driven by an external select loop."""

    def __init__(self, server: Server, path: str, mode: int = 0o660) -> None:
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
        self.clients: dict[int, Peer] = {}

    def fds(self) -> list[int]:
        return [self.sock.fileno(), *(fd for fd, peer in self.clients.items() if not peer.outgoing)]

    def write_fds(self) -> list[int]:
        return [fd for fd, peer in self.clients.items() if peer.outgoing]

    def service(self, ready: list[int], writable: list[int] = ()) -> None:
        for fd in ready:
            if fd == self.sock.fileno():
                self._accept()
            elif fd in self.clients:
                self._read(fd)
        for fd in writable:
            if fd in self.clients:
                self._write(fd)

    def _accept(self) -> None:
        try:
            c, _ = self.sock.accept()
        except (BlockingIOError, OSError):
            return
        if len(self.clients) >= 128:
            c.close()
            return
        try:
            uid = protocol.peer_uid(c)
        except OSError:
            c.close()
            return
        c.setblocking(False)
        self.clients[c.fileno()] = Peer(c, uid)

    def _read(self, fd: int) -> None:
        peer = self.clients[fd]
        try:
            data = peer.sock.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._drop(fd)
            return
        peer.incoming += data
        if len(peer.incoming) > protocol.MAX_MESSAGE:
            self._drop(fd)
            return
        self._respond(fd)

    def _respond(self, fd: int) -> None:
        peer = self.clients[fd]
        while not peer.outgoing and b"\n" in peer.incoming:
            line, _, rest = peer.incoming.partition(b"\n")
            peer.incoming = rest
            if not line.strip():
                continue
            reply = self.server.handle(line, peer.uid)
            peer.outgoing.extend(reply)

    def _write(self, fd: int) -> None:
        peer = self.clients[fd]
        try:
            sent = peer.sock.send(peer.outgoing[:65536])
        except BlockingIOError:
            return
        except OSError:
            self._drop(fd)
            return
        if not sent:
            self._drop(fd)
            return
        del peer.outgoing[:sent]
        if not peer.outgoing:
            self._respond(fd)

    def _drop(self, fd: int) -> None:
        self.clients.pop(fd).sock.close()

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
        ready, writable, _ = select.select(listener.fds(), listener.write_fds(), [], 0.05)
        listener.service(ready, writable)
