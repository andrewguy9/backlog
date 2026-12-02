"""Adapter over reserved's constraint parser (PLAN section 5)."""

from __future__ import annotations

import contextlib
import io


def parse(spec: str) -> list:
    """Return a one-element list of DeviceConstraint, or raise ValueError.

    The grammar belongs to reserved; this only turns its SystemExit into an
    exception the CLI can report.
    """
    from reserved.bin.reserve import parse_device_spec

    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            constraint = parse_device_spec(spec)
    except SystemExit as exc:
        message = str(exc.code) if exc.code not in (None, 0, 1) else err.getvalue().strip()
        message = message.removeprefix("error:").strip()
        raise ValueError(message or f"invalid requirements {spec!r}") from None
    except (ValueError, TypeError) as exc:
        raise ValueError(f"invalid requirements {spec!r}: {exc}") from None
    return [constraint]
