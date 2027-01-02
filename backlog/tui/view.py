"""Pure UI state transitions and cell rendering. No terminal, clock, socket or DB IO."""

from __future__ import annotations

import html
import textwrap
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from .snapshot import Outcomes, Progress, Snapshot, Window


class Style(StrEnum):
    TEXT = "text"
    DIM = "dim"
    HEADER = "header"
    FOCUSED_HEADER = "focused-header"
    RESERVED = "reserved"
    SELECTED = "selected"
    FREE = "free"
    ROW = "row"


@dataclass(frozen=True)
class Cell:
    char: str = " "
    style: Style = Style.TEXT


@dataclass(frozen=True)
class Frame:
    cells: tuple[tuple[Cell, ...], ...]

    @property
    def height(self) -> int:
        return len(self.cells)

    @property
    def width(self) -> int:
        return len(self.cells[0]) if self.cells else 0

    def text(self) -> str:
        return "\n".join("".join(c.char for c in row).rstrip() for row in self.cells) + "\n"

    def runs(self):
        for y, row in enumerate(self.cells):
            x = 0
            while x < len(row):
                end = x + 1
                while end < len(row) and row[end].style == row[x].style:
                    end += 1
                yield y, x, "".join(c.char for c in row[x:end]), row[x].style
                x = end

    def svg(self) -> str:
        """A deterministic off-screen image of the exact same terminal cells."""
        palette = {
            Style.TEXT: ("#e5eaf3", "#14171e"), Style.DIM: ("#a7b2c5", "#14171e"),
            Style.HEADER: ("#69a7f0", "#14171e"), Style.RESERVED: ("#347ed5", "#347ed5"),
            Style.FOCUSED_HEADER: ("#14171e", "#69a7f0"),
            Style.SELECTED: ("#30240d", "#e8b554"), Style.FREE: ("#080a0e", "#080a0e"),
            Style.ROW: ("#30240d", "#e8b554"),
        }
        cw, ch, pad = 9, 20, 12
        parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.width*cw+2*pad}" '
                 f'height="{self.height*ch+2*pad}" role="img" aria-label="Mock backlog top screen">',
                 '<rect width="100%" height="100%" fill="#14171e"/>']
        for y, x, text, style in self.runs():
            fg, bg = palette[style]
            px, py = pad + x*cw, pad + y*ch
            if bg != "#14171e":
                parts.append(f'<rect x="{px}" y="{py}" width="{len(text)*cw}" height="{ch}" fill="{bg}"/>')
            parts.append(f'<text x="{px}" y="{py+15}" fill="{fg}" font-family="Menlo,Consolas,monospace" '
                         f'font-size="14" xml:space="preserve">{html.escape(text)}</text>')
        return "\n".join([*parts, "</svg>"]) + "\n"


def safe_text(text: object) -> str:
    # Predictable single-cell output, including untrusted filenames/arguments.
    text = str(text).encode("ascii", "backslashreplace").decode("ascii")
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in text)


class Canvas:
    def __init__(self, width: int, height: int):
        self.width, self.height = max(1, width), max(1, height)
        self.rows = [[Cell() for _ in range(self.width)] for _ in range(self.height)]

    def put(self, y: int, x: int, text: object, style: Style = Style.TEXT, limit: int | None = None):
        if not 0 <= y < self.height:
            return
        value = safe_text(text)
        if limit is not None:
            value = value[:max(0, limit)]
        for i, char in enumerate(value):
            if 0 <= x+i < self.width:
                self.rows[y][x+i] = Cell(char, style)

    def frame(self) -> Frame:
        return Frame(tuple(tuple(row) for row in self.rows))


@dataclass(frozen=True)
class UiState:
    selected_reservation: str | None = None
    selected_recipe: str | None = None
    selected_submission: str | None = None
    selected_task: str | None = None
    progress_group: str = "recipes"
    focus: str = "reservations"
    window_minutes: int = 15
    queue_sort: str = "priority"
    oldest_first: bool = True
    details: bool = False
    help: bool = False
    quit: bool = False


def reservation_rows(snapshot: Snapshot, state: UiState):
    return sorted(snapshot.reservations,
                  key=lambda r: (r.held_since.timestamp() if r.held_since else float("inf"), r.id),
                  reverse=not state.oldest_first)


def queue_rows(snapshot: Snapshot, state: UiState):
    def key(q):
        value = {"priority": -q.priority, "pending": -q.pending,
                 "wait": q.oldest_queued_at.timestamp() if q.oldest_queued_at else float("inf")}
        return value[state.queue_sort], q.recipe
    return sorted(snapshot.queues, key=key)


def reconcile(state: UiState, snapshot: Snapshot) -> UiState:
    identities = {
        "selected_reservation": {r.id for r in snapshot.reservations},
        "selected_recipe": {q.recipe for q in snapshot.queues},
        "selected_submission": {s.id for s in snapshot.submissions or ()},
        "selected_task": {t.id for t in snapshot.upcoming or ()},
    }
    for field, known in identities.items():
        if getattr(state, field) not in known:
            state = replace(state, **{field: None},
                            details=False if selection_field(state) == field else state.details)
    return state


def selection_field(state: UiState) -> str:
    if state.focus == "reservations":
        return "selected_reservation"
    if state.focus == "upcoming":
        return "selected_task"
    return "selected_recipe" if state.progress_group == "recipes" else "selected_submission"


def update(state: UiState, key: str, snapshot: Snapshot | None) -> UiState:
    if key in ("q", "\x03"):
        return replace(state, quit=True)
    if key == "TAB":
        focuses = ("reservations", "queues", "upcoming")
        return replace(state, focus=focuses[(focuses.index(state.focus)+1) % len(focuses)], details=False)
    if key == "g":
        return replace(state, focus="queues", progress_group="submissions" if state.progress_group == "recipes" else "recipes", details=False)
    if key == "w":
        windows = (15, 60, 1440)
        return replace(state, window_minutes=windows[(windows.index(state.window_minutes)+1) % 3])
    if key == "s":
        if state.focus == "reservations":
            return replace(state, oldest_first=not state.oldest_first)
        if state.focus == "upcoming" or state.progress_group == "submissions":
            return state  # preserve scheduler order and the active-first submission list
        sorts = ("priority", "pending", "wait")
        return replace(state, queue_sort=sorts[(sorts.index(state.queue_sort)+1) % 3])
    if key == "?":
        return replace(state, help=not state.help, details=False)
    if key == "ESC":
        return replace(state, help=False, details=False)
    if key == "ENTER":
        return replace(state, details=not state.details, help=False)
    if snapshot is not None and key in ("UP", "DOWN", "HOME", "END"):
        if state.focus == "reservations":
            ids = [r.id for r in reservation_rows(snapshot, state)]
        elif state.focus == "upcoming":
            ids = [t.id for t in snapshot.upcoming or ()]
        elif state.progress_group == "submissions":
            ids = [s.id for s in snapshot.submissions or ()]
        else:
            ids = [q.recipe for q in queue_rows(snapshot, state)]
        if not ids:
            return state
        field = selection_field(state)
        selected = getattr(state, field)
        if key == "HOME":
            index = 0
        elif key == "END":
            index = len(ids)-1
        elif selected not in ids:
            index = len(ids)-1 if key == "UP" else 0
        else:
            index = max(0, min(len(ids)-1, ids.index(selected)+(1 if key == "DOWN" else -1)))
        return replace(state, **{field: ids[index]})
    return state


def age(start: datetime | None, now: datetime) -> str:
    if start is None:
        return "--"
    seconds = max(0, int((now-start).total_seconds()))
    if seconds >= 3600:
        return f"{seconds//3600}h {seconds//60%60:02}m"
    return f"{seconds//60}m {seconds%60:02}s"


def metrics(outcomes: Outcomes, window: Window | None) -> tuple[str, str, str]:
    if window is None or window.covered_seconds is None:
        return "--", "--", "--"
    complete = outcomes.success + outcomes.failure
    success = f"{100*outcomes.success/complete:.1f}%" if complete else "--"
    failure = f"{100*outcomes.failure/complete:.1f}%" if complete else "--"
    covered = min(window.minutes*60, window.covered_seconds)
    return success, failure, f"{complete*60/covered:.2f}" if covered else "--"


def progress_text(progress: Progress | None, width: int = 24) -> str:
    if progress is None:
        return "unknown"
    if not progress.total:
        return "0/0 --"
    percent = 100*progress.done//progress.total
    text = f"{progress.done}/{progress.total} {percent}%"
    cells = width-len(text)-3  # the bar takes whatever the column leaves after the counts
    if cells >= 3:
        filled = cells*progress.done//progress.total
        text += " ["+"#"*filled+"."*(cells-filled)+"]"
    return text


def progress_details(progress: Progress | None, pending: int) -> list[str]:
    if progress is None:
        return ["Task progress unavailable; restart the updated backlogd"]
    return [f"Retained tasks: {progress.done}/{progress.total} done; {progress.running_tasks} running; {pending} queued",
            f"{progress.success} succeeded; {progress.failure} failed; {progress.cancelled} cancelled",
            "Done includes success, failure and cancellation; resubmitting reopens a task."]


def inputs_text(inputs: str | None, truncated: bool, width: int) -> str:
    """Task input preview clipped to a column, ending in ... whenever anything was left out."""
    if inputs is None:
        return "--"
    text = inputs+("..." if truncated else "")
    return text if len(text) <= width else text[:max(0, width-3)]+"..."


def column_widths(width: int, minimums: list[int], growth: list[tuple[int, int | None]]) -> list[int]:
    """Each column gets its minimum; spare width goes to growth's columns in order, up to each cap (None: the rest)."""
    widths = list(minimums)
    spare = width-sum(minimums)-(len(minimums)-1)
    for index, cap in growth:
        grant = max(0, spare if cap is None else min(spare, cap-widths[index]))
        widths[index] += grant
        spare -= grant
    return widths


def bar_cells(parts: list[tuple[str | None, float]], capacity: float, width: int,
              selected: str | None) -> list[Cell]:
    total = sum(amount for _, amount in parts)
    parts = [*parts, (None, max(0, capacity-total))]
    denominator = max(capacity, total)
    if denominator <= 0:
        return [Cell("?", Style.DIM)] * width
    exact = [amount/denominator*width for _, amount in parts]
    sizes = [int(n) for n in exact]
    for i in sorted(range(len(parts)), key=lambda i: exact[i]-sizes[i], reverse=True)[:width-sum(sizes)]:
        sizes[i] += 1
    result = []
    for (identity, _), size in zip(parts, sizes):
        style = Style.FREE if identity is None else Style.SELECTED if identity == selected else Style.RESERVED
        char = "." if identity is None else "/" if identity == selected else "#"
        result.extend([Cell(char, style)] * size)
    return result


def _table(canvas, y, title, headers, rows, selected, space, widths, *, focused=False):
    title_style = Style.FOCUSED_HEADER if focused else Style.HEADER
    if focused:
        canvas.put(y, 0, " "*canvas.width, title_style)
    canvas.put(y, 0, title, title_style)
    positions = []
    x = 0
    for width, header in zip(widths, headers):
        positions.append(x)
        canvas.put(y+1, x, header, Style.DIM, width)
        x += width+1
    chosen = next((i for i, (identity, _) in enumerate(rows) if identity == selected), 0)
    start = max(0, min(max(0, len(rows)-space), chosen-space//2))
    for offset, (identity, values) in enumerate(rows[start:start+space]):
        is_selected = identity == selected
        style = Style.ROW if is_selected and focused else Style.DIM if is_selected else Style.TEXT
        marker = "> " if is_selected and focused else ". " if is_selected else "  "
        values = (marker+str(values[0]), *values[1:])
        canvas.put(y+2+offset, 0, " "*canvas.width, style)
        for x, width, value in zip(positions, widths, values):
            canvas.put(y+2+offset, x, value, style, width)
    if len(rows) > space:
        canvas.put(y, max(0, canvas.width-18), f"{start+1}-{min(len(rows),start+space)}/{len(rows)}",
                   title_style if focused else Style.DIM)


def render(snapshot: Snapshot | None, state: UiState, size: tuple[int, int], *,
           now: datetime | None = None, error: str | None = None) -> Frame:
    """size is (columns, rows). now is supplied; rendering never reads a clock."""
    width, height = size
    c = Canvas(width, height)
    if snapshot is None:
        c.put(0, 0, "backlog top - waiting for first snapshot", Style.HEADER)
        c.put(2, 0, error or "Connecting...", Style.DIM)
        c.put(height-1, 0, "q quit", Style.DIM)
        return c.frame()
    now = snapshot.captured_at if now is None else now
    minimum_height = max(24, len(snapshot.devices)+20)
    if width < 80 or height < minimum_height:
        c.put(0, 0, f"Resize terminal to at least 80x{minimum_height}", Style.HEADER)
        c.put(2, 0, f"Current: {width}x{height}; q quits without affecting jobs", Style.DIM)
        return c.frame()
    runs = len({r.run_id for r in snapshot.reservations if r.run_id})
    tasks = len({task for r in snapshot.reservations for task in r.task_ids})
    pending = sum(q.pending for q in snapshot.queues)
    c.put(0, 0, f"backlog top | {snapshot.host} | scheduler {snapshot.scheduler}", Style.HEADER)
    status = f"{runs} backlog runs / {tasks} tasks | {pending} queued | snapshot {age(snapshot.captured_at, now)} old"
    c.put(1, 0, "STALE / DISCONNECTED: "+error if error else status, Style.HEADER if error else Style.TEXT)
    window = snapshot.window(state.window_minutes)
    outcomes = window.totals() if window else Outcomes("all")
    coverage = "unknown history"
    if window and window.covered_seconds is not None:
        coverage = (f"{window.covered_seconds/60:g}m recorded" if window.covered_seconds < window.minutes*60 else "complete history")
    if window and window.covered_seconds is not None:
        recent_text = f"{outcomes.success} success | {outcomes.failure} fail | {outcomes.cancelled} cancel | {coverage}"
    else:
        recent_text = "outcomes unknown | history unavailable"
    c.put(2, 0, f"Last {state.window_minutes}m: {recent_text}", Style.DIM)
    success, failure, rate = metrics(outcomes, window)
    c.put(3, 0, f"Success {success} | Fail {failure} | Tasks/Min {rate} (attempts; cancellations separate)")
    if snapshot.resources_error:
        c.put(4, 0, f"Reservations STALE / UNKNOWN ({age(snapshot.resources_at, now)} old): {snapshot.resources_error}", Style.HEADER)
    else:
        c.put(4, 0, f"Reservations sampled {age(snapshot.resources_at, now)} ago", Style.DIM)
    c.put(5, 0, f"DEVICE CAPACITY | selected {state.selected_reservation or '--'} | / selected # other . free", Style.HEADER)
    resource_names = list(dict.fromkeys(b.name for d in snapshot.devices for b in d.budgets))
    slot = (width-10)//max(1, len(resource_names))
    c.put(6, 0, "Device", Style.DIM)
    for i, name in enumerate(resource_names):
        c.put(6, 10+i*slot, name, Style.DIM, slot-1)
    for row, device in enumerate(snapshot.devices, 7):
        c.put(row, 0, device.name, limit=9)
        for i, name in enumerate(resource_names):
            x = 10+i*slot
            budget = next((b for b in device.budgets if b.name == name), None)
            if budget is None:
                c.put(row, x, "n/a", Style.DIM)
                continue
            if snapshot.resources_at is None or budget.capacity is None:
                c.put(row, x, "unknown", Style.DIM)
                continue
            parts = sorted((r.id, r.amount(device.id, name)) for r in snapshot.reservations)
            parts = [(identity, amount) for identity, amount in parts if amount]
            total = sum(amount for _, amount in parts)
            if total > budget.capacity:
                c.put(row, x, f"OVER {total:g}/{budget.capacity:g}{budget.unit}", Style.HEADER, slot-1)
                continue
            value = f"{total:g}/{budget.capacity:g}{budget.unit}"
            bar_width = max(0, slot-len(value)-3)
            for offset, cell in enumerate(bar_cells(parts, budget.capacity, bar_width, state.selected_reservation)):
                c.put(row, x+offset, cell.char, cell.style)
            c.put(row, x+bar_width+1, value, limit=slot-bar_width-1)
    y = 8+len(snapshot.devices)
    free_rows = height-y-9
    queue_space = max(1, (free_rows+2)//3)
    upcoming_space = max(1, (free_rows+1)//3)
    reservation_space = max(1, free_rows-queue_space-upcoming_space)
    title = f"PROGRESS{' [focus]' if state.focus == 'queues' else ''} | {state.progress_group} | g group | retained tasks"
    # The bar widens first, then the inputs preview, then the recipe name; inputs absorb the rest.
    if state.progress_group == "recipes":
        widths = column_widths(width, [14, 1, 22, 4, 6, 9, 8, 9], [(2, 42), (1, 40), (0, 24), (1, None)])
        qr = []
        for q in queue_rows(snapshot, state):
            values = metrics(window.for_recipe(q.recipe) if window else Outcomes(q.recipe), window)
            qr.append((q.recipe, (q.recipe, inputs_text(q.inputs, q.truncated, widths[1]),
                                  progress_text(q.progress, widths[2]), q.runs, q.pending, *values)))
        _table(c, y, title, ("Recipe", "Running inputs", "Done / Total", "Runs", "Queued", "Success %", "Fail %", "Tasks/Min"),
               qr, state.selected_recipe, queue_space, widths, focused=state.focus == "queues")
    else:
        widths = column_widths(width, [10, 12, 3, 22, 4, 6, 6, 9], [(3, 42), (2, 40), (1, 24), (2, None)])
        qr = [(s.id, (s.id[:8], s.recipe, inputs_text(s.inputs, s.truncated, widths[2]), progress_text(s.progress, widths[3]),
                      s.runs, s.pending, s.progress.failure if s.progress else "--", s.progress.cancelled if s.progress else "--"))
              for s in snapshot.submissions or ()]
        if snapshot.submission_count is not None and snapshot.submission_count > len(qr):
            title = f"PROGRESS{' [focus]' if state.focus == 'queues' else ''} | submissions | first {len(qr)}/{snapshot.submission_count} | g group"
        _table(c, y, title, ("Submission", "Recipe", "Inputs", "Done / Total", "Runs", "Queued", "Failed", "Cancelled"),
               qr, state.selected_submission, queue_space, widths, focused=state.focus == "queues")
        if not qr:
            c.put(y+2, 0, "Submission progress unavailable; restart backlogd" if snapshot.submissions is None else "No submissions", Style.DIM)
    y += queue_space+3
    next_rows = [(t.id, (index+1, t.recipe, t.input+("..." if t.truncated else "") or "(no inputs)",
                        t.priority, age(t.queued_at, now), t.submission[:8])) for index, t in enumerate(snapshot.upcoming or ())]
    next_title = "UP NEXT"+(" [focus]" if state.focus == "upcoming" else "")+" | priority / FIFO tasks"
    if snapshot.upcoming is not None and pending > len(next_rows):
        next_title += f" | first {len(next_rows)}/{pending}"
    _table(c, y, next_title, ("#", "Recipe", "Input", "Pri", "Wait", "Submission"),
           next_rows, state.selected_task, upcoming_space, [5, 20, width-53, 4, 9, 10], focused=state.focus == "upcoming")
    if not next_rows:
        c.put(y+2, 0, "Queue preview unavailable; restart backlogd" if snapshot.upcoming is None else "No pending tasks", Style.DIM)
    y += upcoming_space+3
    work_width = width-33
    rr = [(r.id, (r.id, inputs_text(safe_text(r.work), False, work_width), age(r.held_since, now)))
          for r in reservation_rows(snapshot, state)]
    _table(c, y, "ACTIVE RESERVATIONS"+(" [focus]" if state.focus == "reservations" else "")+" | select to highlight budgets", ("Reservation", "Work", "Elapsed"),
           rr, state.selected_reservation, reservation_space, [20, work_width, 10], focused=state.focus == "reservations")
    focus = {"reservations": "R", "queues": "P", "upcoming": "N"}[state.focus]
    c.put(height-1, 0, f"[{focus}] Tab focus | arrows | g group | s sort | w window | Enter details | q quit", Style.DIM)
    if state.details or state.help:
        overlay = ["Keys", "Tab: progress / up next / reservations; arrows: select",
                   "g: recipe/submission progress; s: recipe/reservation sort",
                   "w: recent window; Enter: details; q: quit; Esc: close",
                   "Progress counts retained tasks, including failed and cancelled tasks.",
                   "Up next lists pending tasks in priority/FIFO order; tasks may batch."]
        if state.details:
            reservation = next((r for r in snapshot.reservations if r.id == state.selected_reservation), None)
            if state.focus == "reservations" and reservation:
                overlay = [reservation.id+" | "+reservation.work,
                           f"run {reservation.run_id or '--'} | pid {reservation.pid or '--'} | tasks {', '.join(reservation.task_ids) or '--'}"]
                for allocation in reservation.allocations:
                    overlay.append(allocation.device_id+": "+", ".join(f"{k}={v:g}" for k, v in allocation.resources))
                overlay.append("command: "+" ".join(reservation.command))
            elif state.focus == "upcoming":
                task = next((t for t in snapshot.upcoming or () if t.id == state.selected_task), None)
                overlay = ([f"Task {task.id} | {task.recipe}", f"Submission {task.submission}",
                            f"Priority {task.priority}; queued {age(task.queued_at, now)}; tasks may batch",
                            f"cwd: {task.cwd}", "Input"+(" (preview truncated)" if task.truncated else "")+": "+task.input]
                           if task else ["No queued task selected"])
            elif state.focus == "queues" and state.progress_group == "submissions":
                submission = next((s for s in snapshot.submissions or () if s.id == state.selected_submission), None)
                overlay = ([f"Submission {submission.id} | {submission.recipe}",
                            f"Created {age(submission.created_at, now)} ago; cwd: {submission.cwd}",
                            *progress_details(submission.progress, submission.pending),
                            "Inputs (running first"+(", preview truncated" if submission.truncated else "")+"): "
                            + ("unknown" if submission.inputs is None else submission.inputs or "none")]
                           if submission else ["No submission selected"])
            elif state.focus == "queues":
                overlay = [state.selected_recipe or "No recipe selected"]
                queue = next((q for q in snapshot.queues if q.recipe == state.selected_recipe), None)
                if queue:
                    overlay.extend(progress_details(queue.progress, queue.pending))
                    overlay.append("Running inputs"+(" (preview truncated)" if queue.truncated else "")+": "
                                   + ("unknown" if queue.inputs is None else queue.inputs or "none"))
                if window and state.selected_recipe:
                    o = window.for_recipe(state.selected_recipe)
                    overlay.append(f"Last {state.window_minutes}m: {o.success} successes; {o.failure} failures; {o.cancelled} cancelled attempts")
                matching = [s for s in snapshot.submissions or () if s.recipe == state.selected_recipe]
                overlay.extend(f"Submission {s.id[:8]}: {progress_text(s.progress)}" for s in matching[:5])
                if len(matching) > 5:
                    overlay.append("g switches to submission progress for more rows")
            else:
                overlay = ["No reservation selected"]
        overlay = [part for line in overlay for part in (textwrap.wrap(safe_text(line), width-2,
                    replace_whitespace=False, drop_whitespace=False) or [""])]
        start = max(5, (height-len(overlay)-3)//2)
        count_lines = min(len(overlay)+2, height-start-1)
        for line in range(count_lines):
            c.put(start+line, 0, " "*width, Style.ROW)
        c.put(start, 1, "DETAILS / HELP - Esc closes", Style.ROW)
        for i, line in enumerate(overlay[:count_lines-1]):
            c.put(start+i+1, 1, line, Style.ROW, width-2)
    return c.frame()
