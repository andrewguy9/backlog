"""Turning `task create` input into task argument lists (PLAN 8.2)."""

from __future__ import annotations

import re
import sys
from typing import IO


class InputError(ValueError):
    pass


def read_records(argv: list[str], file: str | None, null: bool, stdin: IO[str] | None = None) -> list[str]:
    """Records from argv, else from -a <file> or stdin.

    Without --null: one record per line, trailing newline tolerated, empty lines
    dropped. With --null: NUL separated, a trailing NUL tolerated.
    """
    if argv:
        return list(argv)
    if file is not None:
        with open(file, "rb") as f:
            data = f.read()
    else:
        src = stdin if stdin is not None else sys.stdin
        data = src.buffer.read() if hasattr(src, "buffer") else src.read().encode()
    text = data.decode("utf-8", errors="surrogateescape")
    if null:
        parts = text.split("\0")
        if parts and parts[-1] == "":
            parts.pop()
        return parts
    return [line for line in text.splitlines() if line != ""]


def chunk(records: list[str], arity: int) -> list[list[str]]:
    if len(records) % arity:
        raise InputError(f"{len(records)} inputs do not divide into tasks of {arity} arguments")
    return [records[i : i + arity] for i in range(0, len(records), arity)]


def split_columns(records: list[str], colsep: str, arity: int) -> list[list[str]]:
    try:
        pattern = re.compile(colsep)
    except re.error as exc:
        raise InputError(f"bad --colsep regex {colsep!r}: {exc}") from None
    tasks = []
    for n, rec in enumerate(records, start=1):
        cols = pattern.split(rec)
        if len(cols) != arity:
            raise InputError(f"line {n}: {len(cols)} columns, expected {arity}: {rec!r}")
        tasks.append(cols)
    return tasks


def tasks_from(argv: list[str], *, file: str | None, null: bool, colsep: str | None, arity: int,
               stdin: IO[str] | None = None) -> list[list[str]]:
    records = read_records(argv, file, null, stdin)
    if colsep is not None:
        return split_columns(records, colsep, arity)
    return chunk(records, arity)
