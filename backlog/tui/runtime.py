"""One snapshot worker and one terminal-owning UI loop; mock and live sources share a seam."""

from __future__ import annotations

import json
import math
import queue
import signal
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from .snapshot import Snapshot
from .view import Frame, Style, UiState, reconcile, render, update


class Source(Protocol):
    def fetch(self) -> Snapshot:
        """Return one immutable snapshot; socket sources enforce finite deadlines."""


class MockSource:
    """A snapshot JSON file, or a replay manifest containing file/error steps."""

    def __init__(self, frames: tuple[Snapshot | str, ...], *, loop: bool = False):
        if not frames:
            raise ValueError("mock replay is empty")
        self.frames, self.loop, self.index = frames, loop, 0

    @classmethod
    def load(cls, path: str | Path, *, loop: bool = False) -> MockSource:
        path = Path(path)
        data = json.loads(path.read_text())
        if "frames" not in data:
            return cls((Snapshot.from_dict(data),), loop=loop)
        frames = []
        for step in data["frames"]:
            repeat = step.get("repeat", 1)
            if not isinstance(repeat, int) or not 1 <= repeat <= 1000:
                raise ValueError("replay repeat must be an integer from 1 to 1000")
            value = (str(step["error"]) if "error" in step else
                     Snapshot.from_dict(json.loads((path.parent / step["file"]).read_text())))
            frames.extend([value] * repeat)
        return cls(tuple(frames), loop=loop)

    def fetch(self) -> Snapshot:
        index = self.index % len(self.frames) if self.loop else min(self.index, len(self.frames)-1)
        self.index += 1
        value = self.frames[index]
        if isinstance(value, str):
            raise ConnectionError(value)
        return value


@dataclass(frozen=True)
class Received:
    at: float
    snapshot: Snapshot | None = None
    error: str | None = None


class Poller:
    """At most one request in flight and one pending result; old frames never pile up."""

    def __init__(self, source: Source, interval: float = 1.0):
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("refresh interval must be positive")
        self.source, self.interval = source, interval
        self.results: queue.Queue[Received] = queue.Queue(maxsize=1)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="backlog-top-snapshot", daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            try:
                snapshot = self.source.fetch()
                result = Received(time.monotonic(), snapshot=snapshot)
            except Exception as exc:
                result = Received(time.monotonic(), error=f"{type(exc).__name__}: {exc}")
            try:
                self.results.get_nowait()
            except queue.Empty:
                pass
            self.results.put_nowait(result)
            # Wait after completion: no catch-up burst after a slow request.
            self.stop.wait(self.interval)

    def latest(self) -> Received | None:
        try:
            return self.results.get_nowait()
        except queue.Empty:
            return None

    def close(self):
        self.stop.set()
        close = getattr(self.source, "close", None)
        if close:
            close()
        self.thread.join(timeout=1.0)


class Session:
    """Test one UI iteration without a TTY, a real clock, sleeping or a worker."""

    def __init__(self, state: UiState | None = None):
        self.state = state or UiState()
        self.snapshot: Snapshot | None = None
        self.error: str | None = None
        self.received_at = 0.0
        self.dirty = True
        self.last_tick: int | None = None
        self.last_size: tuple[int, int] | None = None

    def accept(self, result: Received):
        self.error = result.error
        if result.snapshot is not None:
            if self.snapshot is None or result.snapshot.captured_at != self.snapshot.captured_at:
                self.received_at = result.at
            self.snapshot = result.snapshot
            self.state = reconcile(self.state, result.snapshot)
        self.dirty = True

    def key(self, key: str):
        previous = self.state
        self.state = update(self.state, key, self.snapshot)
        self.dirty = self.dirty or self.state != previous

    def frame(self, now: float, size: tuple[int, int]) -> Frame | None:
        tick = int(now)
        if not self.dirty and tick == self.last_tick and size == self.last_size:
            return None
        logical_now = None if self.snapshot is None else self.snapshot.captured_at + timedelta(seconds=max(0, now-self.received_at))
        result = render(self.snapshot, self.state, size, now=logical_now, error=self.error)
        self.last_tick, self.last_size, self.dirty = tick, size, False
        return result


def interactive(source: Source, state: UiState, interval: float = 1.0, *, initial: Snapshot | None = None) -> int:
    import curses
    import sys
    import termios

    terminal_fd = sys.stdin.fileno()
    original_terminal = termios.tcgetattr(terminal_fd)
    poller = Poller(source, interval)
    session = Session(state)
    if initial is not None:
        session.accept(Received(time.monotonic(), snapshot=initial))

    def run(screen):
        screen.keypad(True)
        screen.timeout(50)  # Keys remain responsive between one-second data polls.
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        attrs = {style: curses.A_NORMAL for style in Style}
        attrs[Style.DIM], attrs[Style.HEADER] = curses.A_DIM, curses.A_BOLD
        attrs[Style.ROW] = attrs[Style.FOCUSED_HEADER] = curses.A_REVERSE | curses.A_BOLD
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                default_bg = -1
            except curses.error:
                default_bg = curses.COLOR_BLACK
            pairs = {
                Style.HEADER: (curses.COLOR_CYAN, default_bg),
                Style.RESERVED: (curses.COLOR_BLUE, curses.COLOR_BLUE),
                Style.SELECTED: (curses.COLOR_BLACK, curses.COLOR_YELLOW),
                Style.FREE: (curses.COLOR_BLACK, curses.COLOR_BLACK),
                Style.ROW: (curses.COLOR_BLACK, curses.COLOR_YELLOW),
                Style.FOCUSED_HEADER: (curses.COLOR_BLACK, curses.COLOR_CYAN),
            }
            for index, (style, (fg, bg)) in enumerate(pairs.items(), 1):
                try:
                    curses.init_pair(index, fg, bg)
                    attrs[style] = curses.color_pair(index) | (curses.A_BOLD if style in (Style.ROW, Style.FOCUSED_HEADER) else curses.A_NORMAL)
                except curses.error:
                    pass
        keys = {curses.KEY_UP: "UP", curses.KEY_DOWN: "DOWN", curses.KEY_HOME: "HOME", curses.KEY_ENTER: "ENTER",
                curses.KEY_END: "END", "\t": "TAB", "\n": "ENTER", "\r": "ENTER", "\x1b": "ESC"}
        while not session.state.quit:
            result = poller.latest()
            if result is not None:
                session.accept(result)
            height, width = screen.getmaxyx()
            frame = session.frame(time.monotonic(), (width, height))
            if frame is not None:
                screen.erase()
                for y, x, text, style in frame.runs():
                    try:
                        screen.addstr(y, x, text, attrs[style])
                    except curses.error:
                        # Bottom-right writes and a resize between sizing/painting.
                        pass
                screen.noutrefresh()
                curses.doupdate()  # curses diffs its virtual screen against the terminal.
            try:
                key = screen.get_wch()
            except curses.error:
                continue
            if key == curses.KEY_RESIZE:
                session.dirty = True
            else:
                session.key(keys.get(key, key if isinstance(key, str) else ""))
        return 0

    poller.start()
    old_term = signal.signal(signal.SIGTERM, lambda *_: session.key("q"))
    try:
        return curses.wrapper(run)
    except KeyboardInterrupt:
        return 0
    finally:
        # wrapper has already restored terminal settings, including on exceptions.
        signal.signal(signal.SIGTERM, old_term)
        try:
            # Also restore flags such as PENDIN that endwin/nocbreak can leave set.
            termios.tcsetattr(terminal_fd, termios.TCSANOW, original_terminal)
        except termios.error:
            pass  # The terminal may have disappeared while exiting.
        poller.close()
