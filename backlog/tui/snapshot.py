"""Versioned input shared by fixtures and the live overview RPC adapter."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any


def timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("snapshot timestamps must include a timezone")
    return result


def number(value: Any) -> float:
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("resource amounts must be finite and nonnegative")
    return result


def count(value: Any) -> int:
    result = int(value)
    if result < 0 or result != value:
        raise ValueError("counts must be nonnegative integers")
    return result


@dataclass(frozen=True)
class Budget:
    name: str
    capacity: float | None
    unit: str


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    budgets: tuple[Budget, ...]


@dataclass(frozen=True)
class Allocation:
    device_id: str
    resources: tuple[tuple[str, float], ...]

    def amount(self, resource: str) -> float:
        return dict(self.resources).get(resource, 0)


@dataclass(frozen=True)
class Reservation:
    id: str
    work: str
    recipe: str | None
    run_id: str | None
    task_ids: tuple[str, ...]
    held_since: datetime | None
    pid: int | None
    command: tuple[str, ...]
    allocations: tuple[Allocation, ...]

    def amount(self, device: str, resource: str) -> float:
        return sum(a.amount(resource) for a in self.allocations if a.device_id == device)


@dataclass(frozen=True)
class Queue:
    recipe: str
    priority: int
    runs: int
    pending: int
    oldest_queued_at: datetime | None


@dataclass(frozen=True)
class Outcomes:
    recipe: str
    success: int = 0
    failure: int = 0
    cancelled: int = 0


@dataclass(frozen=True)
class Window:
    minutes: int
    covered_seconds: float | None
    outcomes: tuple[Outcomes, ...]

    def for_recipe(self, recipe: str) -> Outcomes:
        return next((o for o in self.outcomes if o.recipe == recipe), Outcomes(recipe))

    def totals(self) -> Outcomes:
        return Outcomes("all", *(sum(getattr(o, key) for o in self.outcomes)
                                  for key in ("success", "failure", "cancelled")))


@dataclass(frozen=True)
class Snapshot:
    captured_at: datetime
    resources_at: datetime | None
    host: str
    scheduler: str
    devices: tuple[Device, ...]
    reservations: tuple[Reservation, ...]
    queues: tuple[Queue, ...]
    windows: tuple[Window, ...]
    resources_error: str | None = None

    def window(self, minutes: int) -> Window | None:
        return next((w for w in self.windows if w.minutes == minutes), None)

    @classmethod
    def from_dict(cls, data: dict) -> Snapshot:
        if not isinstance(data, dict):
            raise ValueError("overview snapshot must be an object")
        if data.get("version") != 1:
            raise ValueError("unsupported overview snapshot version")
        captured = timestamp(data["captured_at"])
        if captured is None:
            raise ValueError("captured_at is required")
        devices = tuple(Device(d["id"], d["name"], tuple(
            Budget(b["name"], None if b["capacity"] is None else number(b["capacity"]), b["unit"])
            for b in d["budgets"])) for d in data["devices"])
        reservations = tuple(Reservation(
            r["id"], r["work"], r.get("recipe"), r.get("run_id"), tuple(r.get("task_ids", [])),
            timestamp(r.get("held_since")), r.get("pid"), tuple(r.get("command", [])),
            tuple(Allocation(a["device_id"], tuple((name, number(value))
                  for name, value in a["resources"].items())) for a in r["allocations"]),
        ) for r in data["reservations"])
        queues = tuple(Queue(q["recipe"], int(q["priority"]), count(q["runs"]), count(q["pending"]),
                             timestamp(q.get("oldest_queued_at"))) for q in data["queues"])
        windows = tuple(Window(count(w["minutes"]),
            None if w.get("covered_seconds") is None else number(w["covered_seconds"]),
            tuple(Outcomes(o["recipe"], count(o["success"]), count(o["failure"]), count(o["cancelled"]))
                  for o in w["outcomes"])) for w in data["windows"])
        for values, label in (([d.id for d in devices], "device"),
                              ([r.id for r in reservations], "reservation"),
                              ([q.recipe for q in queues], "recipe"),
                              ([w.minutes for w in windows], "window")):
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate {label} identity")
        for device in devices:
            if len({b.name for b in device.budgets}) != len(device.budgets):
                raise ValueError("duplicate resource budget")
        device_ids = {d.id for d in devices}
        for reservation in reservations:
            if any(a.device_id not in device_ids for a in reservation.allocations):
                raise ValueError("allocation refers to an unknown device")
        for window in windows:
            if not window.minutes or len({o.recipe for o in window.outcomes}) != len(window.outcomes):
                raise ValueError("invalid outcome window")
        return cls(captured, timestamp(data.get("resources_at")), data["host"], data["scheduler"],
                   devices, reservations, queues, windows, data.get("resources_error"))
