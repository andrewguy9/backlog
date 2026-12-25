"""Wire format between `backlog` and `backlogd` (PLAN section 8.0).

Newline-delimited JSON over a Unix stream socket. One request line
``{"id", "method", "args", "kwargs"}``; one response line ``{"id", "result"}``
or ``{"id", "error": {"type", "message"}}``. Model objects travel as tagged
dicts. The caller's uid is never in the message: the daemon reads it from the
kernel (``peer_uid``), which is the whole point of having a socket.
"""

from __future__ import annotations

import dataclasses
import json
import socket
import struct
import sys
from enum import Enum
from typing import Any

from backlog import model

VERSION = 1
MAX_MESSAGE = 16 * 1024 * 1024

_DATACLASSES = {c.__name__: c for c in (model.Task, model.Type, model.Submission, model.ByType, model.BySubmission)}
_ENUMS = {model.State.__name__: model.State}


def _encode(o: Any) -> Any:
    """Pre-pass: json.dumps would print a StrEnum as a bare string, so tag
    enums and dataclasses ourselves before it sees them."""
    if isinstance(o, Enum):
        return {"__enum__": type(o).__name__, "value": o.value}
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return {"__dc__": type(o).__name__, **{f.name: _encode(getattr(o, f.name)) for f in dataclasses.fields(o)}}
    if isinstance(o, dict):
        return {k: _encode(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set, frozenset)):
        return [_encode(v) for v in o]
    return o


def _object_hook(d: dict) -> Any:
    if "__dc__" in d:
        cls = _DATACLASSES[d.pop("__dc__")]
        return cls(**d)
    if "__enum__" in d:
        return _ENUMS[d["__enum__"]](d["value"])
    return d


def dumps(obj: Any) -> bytes:
    return (json.dumps(_encode(obj), separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def loads(line: bytes) -> Any:
    return json.loads(line.decode(), object_hook=_object_hook)


def request(rid: int, method: str, args: list, kwargs: dict) -> bytes:
    return dumps({"id": rid, "v": VERSION, "method": method, "args": args, "kwargs": kwargs})


def response(rid: int, result: Any) -> bytes:
    return dumps({"id": rid, "result": result})


def error(rid: int, exc: BaseException) -> bytes:
    return dumps({"id": rid, "error": {"type": type(exc).__name__, "message": str(exc)}})


def peer_uid(sock: socket.socket) -> int:
    """The uid of the process on the other end, as the kernel reports it."""
    if sys.platform == "darwin":
        # getsockopt(SOL_LOCAL=0, LOCAL_PEERCRED=1) -> struct xucred
        # { u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]; }
        raw = sock.getsockopt(0, 1, 80)
        version, uid = struct.unpack_from("II", raw)
        if version != 0:
            raise OSError("unexpected xucred version")
        return uid
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", raw)
    return uid
