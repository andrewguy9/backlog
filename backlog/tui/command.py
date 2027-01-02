"""Live terminal overview of backlogd and reserved, or a reproducible mock screen."""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from .runtime import MockSource, Received, Session, interactive
from .view import UiState
from .source import LiveSource


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, out, err, **kwargs):
        super().__init__(*args, **kwargs)
        self.out, self.err = out, err

    def _print_message(self, message, file=None):
        if message:
            (self.err if file is sys.stderr else self.out).write(message)


def size(value: str) -> tuple[int, int]:
    try:
        width, height = (int(n) for n in value.lower().split("x"))
        if width < 1 or height < 1:
            raise ValueError
        return width, height
    except ValueError:
        raise argparse.ArgumentTypeError("size must be positive COLSxROWS") from None


def main(argv=None, *, out=None, err=None, stdin=None) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    stdin = sys.stdin if stdin is None else stdin
    parser = Parser(prog="backlog top", description=__doc__, out=out, err=err)
    parser.add_argument("--mock", help="snapshot JSON or replay manifest; no daemon required")
    parser.add_argument("--socket", help="backlogd socket (default: BACKLOG_SOCKET or the usual discovery path)")
    parser.add_argument("--timeout", type=float, default=0.75, help="live snapshot deadline in seconds")
    parser.add_argument("--format", choices=("text", "svg"), help="render one frame instead of opening the TUI")
    parser.add_argument("--output", type=Path, help="write one frame to this file (default format: text)")
    parser.add_argument("--size", type=size, default=(100, 32), help="off-screen size in COLSxROWS")
    parser.add_argument("--select", help="stable reservation identity to highlight")
    parser.add_argument("--window", type=int, choices=(15, 60, 1440), default=15)
    parser.add_argument("--group", choices=("recipes", "submissions"), default="recipes", help="progress grouping; press g to switch in the TUI")
    parser.add_argument("--frame", type=int, default=0, help="replay step to render, including earlier steps")
    parser.add_argument("--age", type=float, default=0, help="advance the mock display clock by seconds")
    parser.add_argument("--interval", type=float, default=1, help="snapshot poll seconds")
    parser.add_argument("--loop", action="store_true", help="repeat the mock replay")
    # Keep the initial PR's development command working; top itself is interactive by default.
    parser.add_argument("--interactive", action="store_true", help=argparse.SUPPRESS)
    try:
        args = parser.parse_args(argv)
        if args.frame < 0 or not math.isfinite(args.age) or args.age < 0 or not math.isfinite(args.interval) or args.interval <= 0:
            parser.error("frame and age must be nonnegative; interval must be positive")
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            parser.error("timeout must be positive")
        if not args.mock and (args.frame or args.age or args.loop):
            parser.error("frame, age and loop require --mock")
        exporting = args.format is not None or args.output is not None
        if args.interactive and exporting:
            parser.error("interactive mode cannot export a static screen")
        if not exporting and (not stdin.isatty() or not out.isatty()):
            parser.error("interactive mode requires a TTY; use --format text or --format svg to render off-screen")
    except SystemExit as exc:
        return int(exc.code or 0)
    state = UiState(selected_reservation=args.select, window_minutes=args.window, progress_group=args.group)
    try:
        source = MockSource.load(args.mock, loop=args.loop) if args.mock else LiveSource(args.socket, timeout=args.timeout)
        initial = None if args.mock else source.fetch()
        if not exporting:
            return interactive(source, state, args.interval, initial=initial)
        session = Session(state)
        for index in range(args.frame+1):
            try:
                session.accept(Received(float(index), snapshot=initial if initial is not None else source.fetch()))
            except ConnectionError as exc:
                session.accept(Received(float(index), error=str(exc)))
        frame = session.frame(args.frame+args.age, args.size)
        assert frame is not None
        output = frame.svg() if args.format == "svg" else frame.text()
        if args.output:
            args.output.write_text(output)
        else:
            out.write(output)
        return 0
    except ConnectionError as exc:
        print(f"backlog top: {exc}", file=err)
        return 3
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"backlog top: {exc}", file=err)
        return 2
