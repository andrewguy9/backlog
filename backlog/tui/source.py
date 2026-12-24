"""Bounded live overview reads; every poll gets a fresh connection."""

from __future__ import annotations

import socket
import threading
import time

from backlog import client, db, paths
from .snapshot import Snapshot


class LiveSource:
    def __init__(self, path: str | None = None, *, timeout: float = 0.75):
        self.path, self.timeout = paths.socket_path(path), timeout
        self.lock = threading.Lock()
        self.closed = False
        self.active = None

    def fetch(self) -> Snapshot:
        connection = None
        started = time.monotonic()
        try:
            with self.lock:
                if self.closed:
                    raise ConnectionError("overview source is closed")
            connection = client.Client(self.path, timeout=self.timeout)
            with self.lock:
                if self.closed:
                    raise ConnectionError("overview source is closed")
                self.active = connection
            connection.timeout = self.timeout-(time.monotonic()-started)
            if connection.timeout <= 0:
                raise TimeoutError("backlogd connection timed out")
            return Snapshot.from_dict(connection.overview())
        except (client.ServerError, db.DbError) as exc:
            if "unknown method" in str(exc):
                raise ConnectionError("backlogd does not support overview; restart it with the updated version") from exc
            raise ConnectionError(str(exc)) from exc
        except (client.DaemonNotRunning, OSError, ValueError, KeyError, TypeError) as exc:
            raise ConnectionError(str(exc)) from exc
        finally:
            with self.lock:
                self.active = None
            if connection is not None:
                connection.close()

    def close(self):
        # Wake an in-flight read when quitting; the worker closes its connection.
        with self.lock:
            self.closed = True
            if self.active is not None:
                try:
                    self.active.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
