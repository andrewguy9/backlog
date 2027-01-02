"""Compatibility entry point; the public command is backlog top."""

import sys

from .command import main

if __name__ == "__main__":
    raise SystemExit(main())
