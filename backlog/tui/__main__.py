"""Developer harness; the production backlog top command is a later integration."""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from .runtime import MockSource, Received, Session, interactive
from .view import UiState


def size(value: str) -> tuple[int, int]:
    try:
        width, height = (int(n) for n in value.lower().split("x"))
        if width < 1 or height < 1:
            raise ValueError
        return width, height
    except ValueError:
        raise argparse.ArgumentTypeError("size must be positive COLSxROWS") from None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mock", required=True, help="snapshot JSON or replay manifest; no daemon required")
    parser.add_argument("--interactive", action="store_true", help="run the real curses input/refresh loop")
    parser.add_argument("--format", choices=("text", "svg"), default="text")
    parser.add_argument("--output", type=Path, help="write a static screen instead of stdout")
    parser.add_argument("--size", type=size, default=(100, 32))
    parser.add_argument("--select", help="stable reservation identity to highlight")
    parser.add_argument("--window", type=int, choices=(15, 60, 1440), default=15)
    parser.add_argument("--frame", type=int, default=0, help="replay step to render, including earlier steps")
    parser.add_argument("--age", type=float, default=0, help="advance the mock display clock by seconds")
    parser.add_argument("--interval", type=float, default=1, help="interactive snapshot poll seconds")
    parser.add_argument("--loop", action="store_true", help="repeat the mock replay")
    args = parser.parse_args(argv)
    if args.frame < 0 or not math.isfinite(args.age) or args.age < 0 or not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("frame and age must be nonnegative; interval must be positive")
    if args.interactive and (args.output or args.format != "text"):
        parser.error("interactive mode cannot export a static screen")
    state = UiState(selected_reservation=args.select, window_minutes=args.window)
    try:
        source = MockSource.load(args.mock, loop=args.loop)
        if args.interactive:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                parser.error("interactive mode requires a TTY; omit --interactive to render off-screen")
            return interactive(source, state, args.interval)
        session = Session(state)
        for index in range(args.frame+1):
            try:
                session.accept(Received(float(index), snapshot=source.fetch()))
            except ConnectionError as exc:
                session.accept(Received(float(index), error=str(exc)))
        frame = session.frame(args.frame+args.age, args.size)
        assert frame is not None
        output = frame.svg() if args.format == "svg" else frame.text()
        if args.output:
            args.output.write_text(output)
        else:
            sys.stdout.write(output)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"mock TUI: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
