"""Worker environment helpers (PLAN sections 1 and 7.5)."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping


def for_venv(base: Mapping[str, str], venv: str) -> dict[str, str]:
    """What `activate` would do: VIRTUAL_ENV, PATH prepend, no PYTHONPATH/PYTHONHOME."""
    env = dict(base)
    bin_dir = os.path.join(venv, "bin")
    env["VIRTUAL_ENV"] = venv
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}" if env.get("PATH") else bin_dir
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    return env


def _pdeathsig() -> None:
    import ctypes
    import signal

    PR_SET_PDEATHSIG = 1
    ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0)


def pdeathsig() -> Callable[[], None] | None:
    """preexec_fn that kills the child when the daemon dies. Linux only."""
    return _pdeathsig if sys.platform.startswith("linux") else None
