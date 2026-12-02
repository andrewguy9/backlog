"""The `backlog` command (PLAN section 8)."""

from __future__ import annotations

import glob
import os
import pwd
import sqlite3
import sys
from typing import IO

from docopt import DocoptExit, docopt

from backlog import __version__, db, format, inputs, paths, script, watch
from backlog.model import BySubmission, ByType, Selector, State, Type, now

USAGE = """backlog

Usage:
    backlog type create [--db=<path>] [--replace] [--priority=<p>] [-N <k>] [-n <k> | -m] [--venv=<dir>] <name> <requirements>
    backlog type list [--db=<path>]
    backlog type show [--db=<path>] <name>
    backlog task create [--db=<path>] [--async] [--dry-run] [--null] [-a <file>] [--colsep=<regex>] <type> [--] [<args>...]
    backlog task watch [--db=<path>] (<type> | --submission=<id>)
    backlog task status [--db=<path>] [--success|--failure|--pending|--in-progress|--cancelled] (<type> | --submission=<id>)
    backlog task clear [--db=<path>] [--success|--failure|--pending|--cancelled] (<type> | --submission=<id>)
    backlog task resubmit [--db=<path>] [--failure|--cancelled] [--batch] (<type> | --submission=<id>)
    backlog task resubmit [--db=<path>] [--batch] <id>...
    backlog task cancel [--db=<path>] [--pending|--in-progress] (<type> | --submission=<id>)
    backlog task cancel [--db=<path>] <id>...
    backlog task logs [--db=<path>] [--all] <id>
    backlog submission list [--db=<path>] [<type>]
    backlog (-h | --help)
    backlog --version

Append -- <script...> to `type create`.

Options:
    --db=<path>         SQLite database. Defaults to BACKLOG_DB or the data dir.
    --replace           Replace an existing type instead of failing.
    --priority=<p>      Integer priority, higher first [default: 0].
    -N <k>              Arguments per task. Defaults to the highest {N} in the script, or 1.
    -n <k>              Maximum arguments per command line; a multiple of -N. Defaults to -N.
    -m                  As many tasks per command line as fit in ARG_MAX.
    --venv=<dir>        Directory containing bin/python for the script.
    --async             Print the submission id and exit instead of watching.
    --dry-run           Print the tasks and command lines; write nothing.
    --null              Read NUL-separated arguments.
    -a <file>           Read arguments from <file> instead of stdin.
    --colsep=<regex>    One task per input line, split into arguments by <regex>.
    -s <id>, --submission=<id>
                        Select the tasks of one submission instead of a whole type.
    --all               Print every run's log, oldest first, not just the latest.
    --batch             Let resubmitted tasks be batched again instead of running alone.
"""

EXIT_OK, EXIT_REFUSED, EXIT_USAGE, EXIT_LOCKED = 0, 1, 2, 3

STATE_FLAGS = {
    "--success": State.SUCCESS,
    "--failure": State.FAILURE,
    "--pending": State.PENDING,
    "--in-progress": State.IN_PROGRESS,
    "--cancelled": State.CANCELLED,
}


class Refused(Exception):
    pass


def _states(args) -> list[State] | None:
    chosen = [s for flag, s in STATE_FLAGS.items() if args.get(flag)]
    return chosen or None


def _selector(conn, args) -> Selector:
    if args["--submission"]:
        return db.resolve_selector(conn, BySubmission(args["--submission"]))
    return db.resolve_selector(conn, ByType(args["<type>"]))


def _ids_or_type(conn, args) -> list[str] | None:
    """For cancel/resubmit: docopt cannot tell `<type>` from a single `<id>`,
    so a positional that names an existing type is a type and anything else
    is a list of id prefixes."""
    if args["<id>"]:
        return list(args["<id>"])
    if args["<type>"] and db.get_type(conn, args["<type>"]) is None:
        return [args["<type>"]]
    return None


def _int(value: str, what: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise Refused(f"{what} must be an integer, not {value!r}") from None


# ---------------------------------------------------------------- commands


def type_create(conn, args, tail: list[str], out: IO[str]) -> int:
    from backlog import constraints

    if not tail:
        raise Refused("type create needs -- <script...>")
    try:
        constraints.parse(args["<requirements>"])
    except ValueError as exc:
        raise Refused(str(exc)) from None
    parsed = script.parse_script(tail)
    try:
        arity = script.resolve_arity(parsed, _int(args["-N"], "-N") if args["-N"] else None)
        if args["-m"]:
            max_args, fill = None, True
        else:
            max_args = _int(args["-n"], "-n") if args["-n"] else arity
            if max_args < 1:
                raise Refused("-n must be at least 1")
            fill = False
        script.validate(parsed, arity, max_args, fill)
    except script.ScriptError as exc:
        raise Refused(str(exc)) from None
    venv = None
    if args["--venv"]:
        venv = os.path.abspath(args["--venv"])
        if not os.path.exists(os.path.join(venv, "bin", "python")):
            raise Refused(f"{venv} has no bin/python")
    t = Type(
        name=args["<name>"], requirements=args["<requirements>"], script=tail, arity=arity,
        priority=_int(args["--priority"], "--priority"), max_args=max_args, fill=fill, venv=venv, created_at=now(),
    )
    replaced = db.put_type(conn, t, replace=bool(args["--replace"]))
    print(f"{'replaced' if replaced else 'created'} type {t.name}", file=out)
    return EXIT_OK


def type_list(conn, args, out: IO[str]) -> int:
    rows = []
    for t in db.list_types(conn):
        per = t.tasks_per_invocation()
        batching = "fill" if per is None else (f"x{per}" if per > 1 else "")
        rows.append([t.name, t.requirements, f"N={t.arity}", batching, format.args_text(t.script)])
    print(format.table(rows), file=out) if rows else None
    return EXIT_OK


def type_show(conn, args, out: IO[str]) -> int:
    t = db.require_type(conn, args["<name>"])
    per = t.tasks_per_invocation()
    lines = [
        f"name          {t.name}",
        f"requirements  {t.requirements}",
        f"script        {format.args_text(t.script)}",
        f"arity         {t.arity}",
        f"batching      {'as many as fit ARG_MAX (-m)' if per is None else (f'{per} tasks per command line (-n {t.max_args})' if per > 1 else 'one task per command line')}",
        f"priority      {t.priority}",
        f"venv          {t.venv or '-'}",
        f"created       {format.local_time(t.created_at)}",
    ]
    print("\n".join(lines), file=out)
    return EXIT_OK


def task_create(conn, args, out: IO[str], err: IO[str], stdin: IO[str] | None) -> int:
    t = db.require_type(conn, args["<type>"])
    try:
        tasks = inputs.tasks_from(
            args["<args>"], file=args["-a"], null=bool(args["--null"]), colsep=args["--colsep"], arity=t.arity,
            stdin=stdin,
        )
    except (inputs.InputError, OSError) as exc:
        raise Refused(str(exc)) from None
    if not tasks:
        raise Refused("no inputs")
    cwd = os.getcwd()
    if args["--dry-run"]:
        for a in tasks:
            print(format.args_text(a), file=out)
        print(file=out)
        parsed = script.parse_script(t.script)
        per = t.tasks_per_invocation()
        i = 0
        while i < len(tasks):
            n = len(tasks) - i if per is None else per
            n = script.fit_batch(parsed, tasks[i : i + n])
            print(format.args_text(script.hydrate(parsed, tasks[i : i + n])), file=out)
            i += n
        print("\n(batches shown as if the queue held only these tasks; the daemon batches by queue state)", file=out)
        return EXIT_OK
    sid = db.create_submission(conn, t, cwd, tasks, user=whoami())
    if args["--async"]:
        print(sid, file=out)
        return EXIT_OK
    return watch.run(conn, BySubmission(sid), out, err)


def task_watch(conn, args, out: IO[str], err: IO[str]) -> int:
    return watch.run(conn, _selector(conn, args), out, err)


def task_status(conn, args, out: IO[str]) -> int:
    rows = [format.task_row(t) for t in db.tasks(conn, _selector(conn, args), _states(args))]
    if rows:
        print(format.table(rows), file=out)
    return EXIT_OK


def _remove_logs(conn, dbpath: str, victims) -> None:
    candidates: set[str] = set()
    for t in victims:
        if t.log:
            candidates.add(t.log)
        candidates.update(glob.glob(paths.log_path(dbpath, t.id, "*")))
    still_used = db.logs_in_use(conn, candidates)
    for p in candidates - still_used:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def task_clear(conn, args, out: IO[str], dbpath: str) -> int:
    victims = db.clear(conn, _selector(conn, args), _states(args))
    _remove_logs(conn, dbpath, victims)
    rows = [format.task_row(t) for t in victims]
    if rows:
        print(format.table(rows), file=out)
    return EXIT_OK


def _by_ids(conn, ids: list[str], err: IO[str]):
    """Resolve prefixes; report failures; return (tasks, had_error)."""
    found, bad = [], False
    for prefix in ids:
        try:
            t = db.get_task(conn, db.resolve_id(conn, "tasks", prefix))
            assert t is not None
            found.append(t)
        except db.DbError as exc:
            print(f"error: {exc}", file=err)
            bad = True
    return found, bad


def task_resubmit(conn, args, out: IO[str], err: IO[str]) -> int:
    batch = bool(args["--batch"])
    ids = _ids_or_type(conn, args)
    if ids is not None:
        found, bad = _by_ids(conn, ids, err)
        ok = []
        for t in found:
            if t.state in (State.FAILURE, State.CANCELLED):
                ok.append(t)
            else:
                print(f"error: task {format.short(t.id)} is {t.state}; only failed or cancelled tasks can be resubmitted", file=err)
                bad = True
        db.resubmit_rows(conn, ok, batch)
        for t in ok:
            print(f"{format.short(t.id)}  {format.args_text(t.args)}  pending{'' if batch else ' (solo)'}", file=out)
        return EXIT_REFUSED if bad else EXIT_OK
    victims = db.resubmit(conn, _selector(conn, args), _states(args), batch)
    for t in victims:
        print(f"{format.short(t.id)}  {format.args_text(t.args)}  pending{'' if batch else ' (solo)'}", file=out)
    return EXIT_OK


def task_cancel(conn, args, out: IO[str], err: IO[str]) -> int:
    ids = _ids_or_type(conn, args)
    if ids is not None:
        found, bad = _by_ids(conn, ids, err)
        ok = []
        for t in found:
            if t.state in (State.PENDING, State.IN_PROGRESS):
                ok.append(t)
            else:
                print(f"error: task {format.short(t.id)} is {t.state}; only pending or in_progress tasks can be cancelled", file=err)
                bad = True
        cancelled, requested = db.cancel_rows(conn, ok)
    else:
        bad = False
        cancelled, requested = db.cancel(conn, _selector(conn, args), _states(args))
    for t in cancelled:
        print(f"{format.short(t.id)}  {format.args_text(t.args)}  cancelled", file=out)
    for t in requested:
        print(f"{format.short(t.id)}  {format.args_text(t.args)}  cancel requested", file=out)
    return EXIT_REFUSED if bad else EXIT_OK


def task_logs(conn, args, out: IO[str], dbpath: str) -> int:
    (prefix,) = args["<id>"]
    t = db.get_task(conn, db.resolve_id(conn, "tasks", prefix))
    assert t is not None
    if args["--all"]:
        files = sorted(glob.glob(paths.log_path(dbpath, t.id, "*")), key=os.path.getmtime)
        if t.log and t.log not in files and os.path.exists(t.log):
            files.append(t.log)
        if not files:
            raise Refused("no log yet")
        for p in files:
            print(f"==> {os.path.basename(p)} <==", file=out)
            _cat(p, out)
        return EXIT_OK
    if not t.log or not os.path.exists(t.log):
        raise Refused("no log yet")
    _cat(t.log, out)
    return EXIT_OK


def _cat(path: str, out: IO[str]) -> None:
    out.flush()
    with open(path, "rb") as f:
        data = f.read()
    out.write(data.decode("utf-8", errors="replace"))
    out.flush()


def submission_list(conn, args, out: IO[str]) -> int:
    if args["<type>"]:
        db.require_type(conn, args["<type>"])
    rows = [
        [
            format.short(r["id"]), r["type"], r["user"] or "-", format.local_time(r["created_at"]),
            f"{r['done']}/{r['total']}", f"{r['failed']} failed",
        ]
        for r in db.list_submissions(conn, args["<type>"])
    ]
    if rows:
        print(format.table(rows), file=out)
    return EXIT_OK


# ---------------------------------------------------------------- entry


def whoami() -> str:
    """Who is submitting, for `submission list` on a shared queue."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def split_script(argv: list[str]) -> tuple[list[str], list[str]]:
    """For `type create`, everything after the first `--` is the script."""
    if argv[:2] == ["type", "create"] and "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1 :]
    return argv, []


def main(argv: list[str] | None = None, out: IO[str] | None = None, err: IO[str] | None = None,
         stdin: IO[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    err = err or sys.stderr
    head, tail = split_script(argv)
    try:
        args = docopt(USAGE, argv=head, version=f"backlog {__version__}")
    except DocoptExit as exc:
        print(exc, file=err)
        return EXIT_USAGE
    except SystemExit:
        return EXIT_OK  # --help / --version printed by docopt
    dbpath = paths.db_path(args["--db"])
    try:
        try:
            paths.ensure_dirs(dbpath)
            conn = db.open_db(dbpath)
        except PermissionError as exc:
            raise Refused(
                f"cannot open {dbpath}: {exc.strerror}. On a shared install you must be in the group that owns"
                f" {os.path.dirname(dbpath)}; otherwise set BACKLOG_HOME for a private queue."
            ) from None
        try:
            return dispatch(conn, args, tail, out, err, stdin, dbpath)
        finally:
            conn.close()
    except (Refused, db.DbError) as exc:
        print(f"error: {exc}", file=err)
        return EXIT_REFUSED
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            print(f"error: database is locked: {dbpath}", file=err)
            return EXIT_LOCKED
        raise


def dispatch(conn, args, tail, out, err, stdin, dbpath) -> int:
    if args["type"]:
        if args["create"]:
            return type_create(conn, args, tail, out)
        if args["list"]:
            return type_list(conn, args, out)
        return type_show(conn, args, out)
    if args["submission"]:
        return submission_list(conn, args, out)
    if args["create"]:
        return task_create(conn, args, out, err, stdin)
    if args["watch"]:
        return task_watch(conn, args, out, err)
    if args["status"]:
        return task_status(conn, args, out)
    if args["clear"]:
        return task_clear(conn, args, out, dbpath)
    if args["resubmit"]:
        return task_resubmit(conn, args, out, err)
    if args["cancel"]:
        return task_cancel(conn, args, out, err)
    if args["logs"]:
        return task_logs(conn, args, out, dbpath)
    raise AssertionError("unreachable")


if __name__ == "__main__":
    sys.exit(main())
