"""States, transitions and row types (PLAN section 4)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum


class State(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"


TERMINAL = frozenset({State.SUCCESS, State.FAILURE, State.CANCELLED})

# (from, to) pairs the daemon and CLI may perform. Section 4.3.
TRANSITIONS: frozenset[tuple[State, State]] = frozenset(
    {
        (State.PENDING, State.IN_PROGRESS),
        (State.IN_PROGRESS, State.SUCCESS),
        (State.IN_PROGRESS, State.FAILURE),
        (State.IN_PROGRESS, State.CANCELLED),
        (State.IN_PROGRESS, State.PENDING),
        (State.PENDING, State.CANCELLED),
        (State.FAILURE, State.PENDING),
        (State.CANCELLED, State.PENDING),
    }
)


class IllegalTransition(Exception):
    pass


def check_transition(src: State, dst: State) -> None:
    if (src, dst) not in TRANSITIONS:
        raise IllegalTransition(f"{src} -> {dst}")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def dumps(items: list[str]) -> str:
    return json.dumps(items, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class Type:
    name: str
    requirements: str
    script: list[str]
    arity: int
    priority: int
    max_args: int | None
    fill: bool
    venv: str | None
    created_at: str
    uid: int = -1  # the owner; set by the daemon from the connection, never by the client

    @classmethod
    def from_row(cls, r) -> "Type":
        return cls(
            name=r["name"], requirements=r["requirements"], script=json.loads(r["script"]),
            arity=r["arity"], priority=r["priority"], max_args=r["max_args"], fill=bool(r["fill"]),
            venv=r["venv"], created_at=r["created_at"], uid=r["uid"],
        )

    def tasks_per_invocation(self) -> int | None:
        """None means unbounded (-m)."""
        if self.fill:
            return None
        return (self.max_args or self.arity) // self.arity


@dataclass(frozen=True)
class Task:
    rowid: int
    id: str
    submission: str
    type: str
    args: list[str]
    cwd: str
    state: State
    priority: int
    exit_code: int | None
    signal: int | None
    pid: int | None
    log: str | None
    cancel_requested: bool
    solo: bool
    submitted_at: str
    started_at: str | None
    finished_at: str | None
    uid: int = -1  # the submitter, copied from the submission so a row carries its owner

    @classmethod
    def from_row(cls, r) -> "Task":
        return cls(
            rowid=r["rowid"], id=r["id"], submission=r["submission"], type=r["type"],
            args=json.loads(r["args"]), cwd=r["cwd"], state=State(r["state"]), priority=r["priority"],
            exit_code=r["exit_code"], signal=r["signal"], pid=r["pid"], log=r["log"],
            cancel_requested=bool(r["cancel_requested"]), solo=bool(r["solo"]),
            submitted_at=r["submitted_at"], started_at=r["started_at"], finished_at=r["finished_at"],
            uid=r["uid"],
        )


@dataclass(frozen=True)
class Submission:
    id: str
    type: str
    cwd: str
    created_at: str
    uid: int = -1
    user: str = ""


@dataclass(frozen=True)
class ByType:
    name: str


@dataclass(frozen=True)
class BySubmission:
    id: str


Selector = ByType | BySubmission
