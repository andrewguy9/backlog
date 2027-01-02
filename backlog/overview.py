"""Daemon overview producer. Only the bounded reserved sampler runs off-thread."""

from __future__ import annotations

import json
import shlex
import socket
import threading
import time
from datetime import UTC, datetime

from backlog import db, protocol
from backlog.model import now
from backlog.tui.snapshot import Snapshot


def read_reserved(path: str | None, timeout: float = 0.75) -> dict:
    """Structured status RPC, with one deadline across discovery, write and read."""
    from reserved.paths import client_socket_paths
    from reserved.protocol import status_request_to_wire

    deadline = time.monotonic()+timeout
    candidates = client_socket_paths(path)
    for index, candidate in enumerate(candidates):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            def remaining():
                left = deadline-time.monotonic()
                if left <= 0:
                    raise TimeoutError("reserved status timed out")
                sock.settimeout(left)
            try:
                remaining()
                sock.connect(candidate)
            except (FileNotFoundError, ConnectionRefusedError):
                if index+1 == len(candidates):
                    raise
                continue
            remaining()
            sock.sendall(status_request_to_wire())
            buf = bytearray()
            while b"\n" not in buf:
                remaining()
                data = sock.recv(min(65536, protocol.MAX_MESSAGE+1-len(buf)))
                if not data:
                    raise ConnectionError("reserved closed the status connection")
                buf.extend(data)
                if len(buf) > protocol.MAX_MESSAGE:
                    raise ValueError("reserved status exceeds message limit")
            return json.loads(buf.partition(b"\n")[0])
    raise ConnectionError("no reserved socket candidates")


UNITS = {"ram": "MiB"}  # reserved configures ram in MiB; sms and threads are plain counts


def resources(status: dict, captured: str) -> dict:
    """Shape reserved's open-vocabulary status: a device is a metadata map plus a
    capacity map keyed by resource name, and an allocation is the device name plus
    one key per claimed resource. Resource names pass through unchanged."""
    devices = []
    counts: dict[str, int] = {}
    for d in status["devices"]:
        kind = d["metadata"].get("type", "device")
        index = counts.get(kind, 0)
        counts[kind] = index+1
        devices.append({"id": d["name"], "name": f"{kind}{index}", "budgets": [
            {"name": name, "capacity": capacity, "unit": UNITS.get(name, "")}
            for name, capacity in sorted(d["capacity"].items())
        ]})
    leases = []
    for r in status["reservations"]:
        allocations = [{"device_id": a["name"],
                        "resources": {name: amount for name, amount in a.items() if name != "name"}}
                       for a in r["allocations"]]
        if r["label"] == "backlogd" and all(not any(a["resources"].values()) for a in allocations):
            continue  # the daemon's zero-size liveness sentinel
        leases.append({"id": r["id"], "work": r["label"],
                       "held_since": datetime.fromtimestamp(r["created_at"], UTC).isoformat(),
                       "allocations": allocations})
    result = {"devices": devices, "reservations": leases, "resources_at": captured}
    # Validate at the boundary; malformed reserved data becomes a source error,
    # rather than taking the database part of the overview offline.
    Snapshot.from_dict(dict(result, version=1, captured_at=captured, host="", scheduler="",
                            queues=[], windows=[]))
    return result


class ResourceSampler:
    def __init__(self, path: str | None, *, interval: float = 1.0, reader=read_reserved):
        self.path, self.interval, self.reader = path, interval, reader
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.value = {"devices": [], "reservations": [], "resources_at": None}
        self.error: str | None = "waiting for reserved status"
        self.thread = threading.Thread(target=self._run, name="backlog-reserved-status", daemon=True)

    def start(self):
        self.thread.start()

    def sample(self):
        try:
            value = resources(self.reader(self.path), now())
        except Exception as exc:
            with self.lock:
                self.error = f"{type(exc).__name__}: {exc}"
        else:
            with self.lock:
                self.value, self.error = value, None

    def _run(self):
        while not self.stop.is_set():
            self.sample()
            self.stop.wait(self.interval)

    def latest(self) -> dict:
        with self.lock:
            return dict(self.value, resources_error=self.error)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=1.0)


def inputs_preview(args_rows: list[tuple[str, bool]]) -> tuple[str, bool]:
    """Task argument lists as one shell-quoted line, capped at 512 characters with a truncation flag."""
    texts = [raw if cut else shlex.join(json.loads(raw)) for raw, cut in args_rows]
    text = ", ".join(texts)
    return text[:512], any(cut for _, cut in args_rows) or len(text) > 512


def build(conn, resource_data: dict, *, scheduler="running", commands=None, lease_ids=None) -> dict:
    captured = now()
    rows = db.overview_rows(conn, captured)
    by_id = {t["id"]: t for t in rows["running"]}
    by_run: dict[tuple, list] = {}
    for t in rows["running"]:
        by_run.setdefault((t["pid"], t["log"]), []).append(t)
    matched = set()
    leases = []
    unsampled = 0

    def associate(lease, batch):
        head = batch[0]
        run = (head["pid"], head["log"])
        matched.add(run)
        previews = [(t["args"], False) for t in batch[:db.INPUT_PREVIEW] if t["args"] != "[]"]
        inputs, truncated = inputs_preview(previews)
        work = head["type"]
        if inputs:
            work += ": "+inputs+("..." if truncated or len(batch)>db.INPUT_PREVIEW else "")
        return dict(lease, work=work, recipe=head["type"], run_id=head["log"],
                    task_ids=[t["id"] for t in batch], pid=head["pid"],
                    command=list((commands or {}).get(head["pid"], [])))

    for r in resource_data["reservations"]:
        task = by_id.get(r["work"].removeprefix("backlog:")) if r["work"].startswith("backlog:") else None
        if task and lease_ids is not None and lease_ids.get(task["pid"]) != r["id"]:
            task = None  # an old sampled lease must not attach to a retry of the same task
        batch = by_run[(task["pid"], task["log"])] if task else None
        leases.append(associate(r, batch) if batch else r)
    for run, batch in by_run.items():
        if run not in matched:
            unsampled += 1
            # A newly launched process may precede the next reserved sample.
            # Preserve its counts without inventing a lease or device allocation.
            leases.append(associate({"id": (lease_ids or {}).get(batch[0]["pid"]) or "run:"+str(batch[0]["log"]),
                "held_since": batch[0]["started_at"], "allocations": []}, batch))
    error = resource_data.get("resources_error")
    if unsampled and not error:
        error = f"{unsampled} running lease(s) awaiting reserved sample"
    running_inputs: dict[str, list] = {}
    for t in rows["running"]:
        running_inputs.setdefault(t["type"], []).append((t["args"], False))
    submission_inputs: dict[str, list] = {}
    for row in rows["inputs"]:
        submission_inputs.setdefault(row["submission"], []).append((row["args_json"], bool(row["truncated"])))
    for row in [*rows["queues"], *rows["submissions"]]:
        row["progress"] = {key: row.pop(key) for key in ("total", "running_tasks", "success", "failure", "cancelled")}
        row.pop("submission_count", None)
        if "id" in row:
            previews, covered = submission_inputs.get(row["id"], []), row["progress"]["total"]
        else:
            previews, covered = running_inputs.get(row["recipe"], [])[:db.INPUT_PREVIEW], row["progress"]["running_tasks"]
        row["inputs"], truncated = inputs_preview(previews)
        row["truncated"] = truncated or len(previews) < covered  # more tasks than the preview names
    upcoming = []
    for row in rows["upcoming"]:
        row["input"], row["truncated"] = inputs_preview([(row.pop("args_json"), bool(row["truncated"]))])
        upcoming.append(row)
    return dict(resource_data, version=1, captured_at=captured, host=socket.gethostname(), resources_error=error,
                scheduler=scheduler, reservations=leases, queues=rows["queues"], windows=rows["windows"],
                upcoming=upcoming, submissions=rows["submissions"], submission_count=rows["submission_count"])
