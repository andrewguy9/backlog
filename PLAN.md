# Backlog implementation plan

This plan turns [README.md](README.md) into two programs, `backlog` and
`backlogd`, built on `docopt-ng` and the `reserved` SDK. It is written to be
followed top to bottom: dependencies and layout, then the data model, then
each module, then the daemon, then tests, then milestones. Decisions that the
README leaves open are made here and marked **Decision** so they are easy to
find and revisit.

## 1. Dependencies and constraints

**Python 3.11 or newer.** `reserved` requires 3.11, and we use
`subprocess.Popen(process_group=...)` and `datetime.UTC`, which arrived in 3.11.
The checked-in `env/` is Python 3.14.

**Only the standard library plus two packages:**

| Package     | Why                                                        |
|-------------|------------------------------------------------------------|
| `docopt-ng` | Argument parsing for both commands. `reserved` already depends on `docopt-ng>=0.9,<1`, and it is the maintained fork. |
| `reserved`  | Installed from `git+https://github.com/andrewguy9/Reserved.git`. Provides `reserved.sdk`. |

**Fix needed now:** `requirements.txt` lists `docopt`, which installs the
unmaintained 0.6.2 as `docopt.py`, next to the `docopt/` package that
`reserved` pulls in through `docopt-ng`. Python picks the package directory,
so it happens to work, but the two fight over the same module name on
upgrade. Change the line to `docopt-ng` and uninstall `docopt` from the venv.

**SDK surface we rely on**, verified against the installed `reserved` 0.1.0:

| Name | Use |
|------|-----|
| `reserved.bin.reserve.parse_device_spec(str)` | Turns the type's requirements string into a `DeviceConstraint`. The one parser; we do not write our own. |
| `sdk.Reservation(label, *constraints)` as a context manager | One per launched process. Acquired on enter, our copy of the lease closed on exit. |
| `Reservation.popen(args, env=, **popen_kwargs)` | Launches the child with the lease fd in `pass_fds` and `child_env(env)` as its environment. Sets `CUDA_VISIBLE_DEVICES`, `RESERVED_FD`, `RESERVED_ID`, `RESERVED_DEVICE`, `RESERVED_DEVICES`. |
| `Reservation.check()` | Opt-in liveness check. Used on one sentinel lease only, to notice a `reserved` restart (7.6). |
| `sdk.ReservationError` | Raised when the solver finds no fitting device or the daemon rejects the request. Means "does not fit right now". |
| `sdk.DaemonNotRunningError` | Subclass of `ReservationError`. Socket missing or refused. Fatal to `backlogd`. |
| `sdk.ReservationExpiredError` | Lease closed under us. Fatal to `backlogd`. |

**The lease is a file descriptor, and that is the whole release model.** The
child inherits a copy through `popen`; `reserved` returns the capacity when
the last copy closes, which is when the child exits, however it exits. So
`backlogd` leaves the `with` block right after `popen` and holds nothing.
That is better than holding the lease for the child's lifetime: if `backlogd`
crashes while children run, their leases stay valid and the hardware stays
accounted for until they finish.

**The constraint language and solver are a black box.** They are under
active development in `reserved`. `backlog` stores the requirements string
verbatim, hands it to `parse_device_spec` at launch, and never inspects the
result. The one wrinkle is that the parser lives in `reserved.bin.reserve`
rather than `reserved.sdk` and exits the process on a bad string; the adapter
in section 5 contains that. When the parser moves, one import changes.

One private helper we do copy: the venv environment builder is
`reserved.sdk.client._python_environment`. Ours sets `VIRTUAL_ENV`, prepends
`<venv>/bin` to `PATH`, and drops `PYTHONPATH` and `PYTHONHOME`, which is all
it does.

## 2. Package layout

```
backlog/
  pyproject.toml
  README.md
  PLAN.md
  backlog/
    __init__.py       version string
    paths.py          data dir, db path, lock path, log dir, log path
    db.py             schema, connection factory, every SQL statement
    model.py          State enum, Type and Task dataclasses, transitions
    constraints.py    adapter over reserved's parse_device_spec
    script.py         placeholder parsing, arity, substitution, ARG_MAX trimming
    env.py            venv environment, PR_SET_PDEATHSIG preexec
    cli.py            `backlog` entry point (docopt)
    daemon.py         `backlogd` entry point (docopt) and the scheduler loop
    runner.py         launch one batch: reservation, popen, log header
    format.py         status table rendering
  deploy/
    backlogd.service       systemd user unit
    com.backlog.backlogd.plist   launchd agent
  tests/
    test_constraints.py
    test_script.py
    test_db.py
    test_cli.py
    test_daemon.py         loop with a fake reservation layer
    test_integration.py    real reserved daemon, cpu-only config
```

`pyproject.toml` declares two console scripts:

```toml
[project.scripts]
backlog  = "backlog.cli:main"
backlogd = "backlog.daemon:main"
```

The CLI never imports `reserved`. Only `daemon.py` and `runner.py` do, so
`backlog task status` works on a machine where `reserved` is not running.

## 3. Paths

`paths.py` resolves everything from one root, so tests can redirect it with
one environment variable.

| Item     | Default                                   | Override |
|----------|-------------------------------------------|----------|
| data dir | `$XDG_DATA_HOME/backlog` or `~/.local/share/backlog` | `BACKLOG_HOME` |
| database | `<data dir>/backlog.db`                   | `--db` on both commands, or `BACKLOG_DB` |
| lock     | `<database>.lock`                         | derived from the database path |
| logs     | `<directory of database>/logs/<task id>.<pid>.log` | derived from the database path |

**Decision:** same default on macOS and Linux. `~/Library/Application Support`
would be the macOS convention, but one path is easier to document and the
README already says "the backlog data directory".

The CLI creates the data dir and the logs dir on first use with mode 0o700.

## 4. Data model

### 4.1 Schema

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);                                 -- holds schema_version = 1

CREATE TABLE IF NOT EXISTS types (
    name         TEXT PRIMARY KEY,
    requirements TEXT    NOT NULL,  -- raw DSL string, re-parsed by the daemon
    script       TEXT    NOT NULL,  -- JSON array of strings
    arity        INTEGER NOT NULL,  -- --arity, or derived from the script
    priority     INTEGER NOT NULL DEFAULT 0,
    max_args     INTEGER NOT NULL DEFAULT 1,
    venv         TEXT,              -- absolute path or NULL
    created_at   TEXT    NOT NULL   -- ISO 8601 UTC
);

CREATE TABLE IF NOT EXISTS tasks (
    rowid            INTEGER PRIMARY KEY,          -- internal only
    id               TEXT    NOT NULL UNIQUE,      -- uuid4, hex with dashes; the only identity
    type             TEXT    NOT NULL REFERENCES types(name),
    args             TEXT    NOT NULL,             -- JSON array of strings
    cwd              TEXT    NOT NULL,             -- absolute
    state            TEXT    NOT NULL,             -- see model.State
    priority         INTEGER NOT NULL,             -- copied from type at submit
    exit_code        INTEGER,                      -- NULL until finished
    signal           INTEGER,                      -- NULL unless killed by signal
    pid              INTEGER,                      -- NULL unless in_progress
    log              TEXT,                         -- path of the most recent run's log
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    solo             INTEGER NOT NULL DEFAULT 0,  -- 1: never batch this task
    submitted_at     TEXT    NOT NULL,
    started_at       TEXT,
    finished_at      TEXT
);

CREATE INDEX IF NOT EXISTS tasks_queue
    ON tasks (state, priority DESC, rowid ASC);
```

Notes on the schema:

- **The UUID is the only identity.** There is no unique constraint on
  `(type, args)` and no `--replace` for tasks. Submitting the same arguments
  twice makes two rows, both run, and the user removes mistakes with `cancel`
  or `clear`. This avoids choosing whether `cwd` is part of a task's
  identity, a question with no right answer. `args` is still stored as
  canonical JSON (`json.dumps(list, separators=(",", ":"), ensure_ascii=False)`)
  so it round-trips exactly.
- **`priority` is copied onto the task** at submit time so the queue query is
  a single index scan with no join. `type create --replace` updates pending
  tasks' priority in the same transaction so the copy never goes stale.
- **`rowid` is the tie-breaker** for submission order. It is monotonic within
  a database as long as we never delete the highest row and reuse it, which
  SQLite only does if `AUTOINCREMENT` is absent and the max row is deleted. Use
  `INTEGER PRIMARY KEY AUTOINCREMENT` to rule that out. It still never appears
  in the interface.
- **`log`** is the path of the task's most recent run's log file, named
  `<head task id>.<pid>.log`. Every task in a batch records the same path.
  One run, one file: a resubmitted task gets a new pid and a new file, and
  the old one stays on disk until the task is cleared.
- **`exit_code` and `signal`** are separate columns. `Popen.returncode` is
  negative for a signal; the runner splits it into the two columns so status
  can print `signal=TERM` without decoding.
- **Schema versioning:** `meta.schema_version`. Version 1 ships; a future
  version runs an in-process migration on open. Refuse to open a newer schema.

### 4.2 Connection handling

`db.connect(path)` returns a `sqlite3.Connection` with:

- `timeout=5.0` (busy timeout, since the CLI and the daemon both write),
- `isolation_level=None` and explicit `BEGIN IMMEDIATE` for every write, so a
  write transaction takes the lock up front instead of failing on upgrade,
- `row_factory=sqlite3.Row`,
- the pragmas above applied on every open (`journal_mode` persists, the rest
  do not).

Every write in `db.py` is one short transaction. The daemon never holds a
transaction open across a `reserved` call or a `popen`.

### 4.3 States and transitions

```python
class State(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"
```

| From         | To           | Who                     | How |
|--------------|--------------|-------------------------|-----|
| (new)        | pending      | `task create`           | insert |
| pending      | in_progress  | daemon                  | claim (see 7.4) |
| in_progress  | success      | daemon                  | reap, returncode 0 |
| in_progress  | failure      | daemon                  | reap, returncode nonzero or signal; or spawn failure (126/127) |
| in_progress  | cancelled    | daemon                  | reap after `cancel_requested` |
| in_progress  | pending      | daemon                  | reap, batch-mate was cancelled; `log` kept |
| in_progress  | failure      | daemon startup sweep    | orphaned by a crash, `exit_code` NULL |
| pending      | cancelled    | `task cancel`           | direct update |
| failure      | pending      | `task resubmit`         | direct update, clears exit/signal/pid, sets `solo = 1` unless `--batch`; `log` kept until the next run overwrites it |
| cancelled    | pending      | `task resubmit`         | same |
| any but in_progress | (deleted) | `task clear`         | delete |

`model.py` holds this table as data so `db.py` can assert a transition is
legal before writing and the tests can enumerate it.

## 5. Requirements (`constraints.py`)

```python
def parse(spec: str) -> list[DeviceConstraint]
```

A ten-line adapter over `reserved.bin.reserve.parse_device_spec`:

- Calls it inside `contextlib.redirect_stderr` and catches `SystemExit`, so a
  bad string becomes a `ValueError` carrying the parser's own message instead
  of killing the CLI.
- Wraps the single `DeviceConstraint` in a list, because `Reservation` takes
  `*constraints`.

That is all it knows. The grammar, the field names, and what the solver does
with them belong to `reserved`. `backlog type create` calls `parse` only to
reject strings that will fail at launch; it stores the raw text. The daemon
parses again at every launch, so a type outlives changes to the constraint
class, and if the parser is renamed or moved into `reserved.sdk` the adapter
is the only file that changes.

## 6. Scripts and placeholders (`script.py`)

### 6.1 Grammar

A script is `list[str]`. Within each element:

- `@@` is the batch placeholder. It must be an entire element by itself; `@@`
  embedded in a longer argument is an error, because it expands to zero or
  more separate arguments and cannot be spliced into text.
- `@1`..`@9` are positional placeholders and may appear anywhere in an
  element, any number of times. `@10` is `@1` followed by the literal `0`,
  matching the README's `@1..@9` range.
- `@` followed by anything else is literal. There is no escape; a script that
  needs a literal `@1` is out of scope for v1 and the help text says so.

### 6.2 Arity

```python
def inferred_arity(script: list[str]) -> int
def resolve_arity(script: list[str], declared: int | None) -> int
```

`inferred_arity` is the highest `N` in any `@N`, or 1 if the script only uses
`@@`, or 1 if it uses neither (so a placeholder-free script still gets one
argument per task and simply ignores it; this is what `xargs` does with a
utility that takes no input).

`resolve_arity` returns `declared` when `--arity` was given, else the
inferred value. The explicit form exists for workers whose arguments come in
groups but whose script only uses `@@`: `upscale.py (<src> <dst>)...` is
`--arity=2 -n 10 -- python upscale.py @@`, and `@@` then lays the batch out
flat as `src1 dst1 src2 dst2 ...`, which is exactly the worker's grammar.
Validation at type create:

- `--arity` below the inferred arity: error, a positional would be missing.
- `--arity` less than 1: error.
- `@@` together with `@2` or higher: error.
- `@@` with `@1`: allowed. `@1` expands to the head task's first argument;
  the help text says this is for things like a log name and not for work.
- `max_args > 1` without `@@`: error, the extra tasks would be silently dropped.

### 6.3 Substitution

```python
def render(script: list[str], head_args: list[str], batch_args: list[str]) -> list[str]
```

Walks the script; an element equal to `@@` is replaced by all of `batch_args`;
any other element has each `@N` replaced by `head_args[N-1]`. A missing
positional (`@3` with two args) is a type-create-time error caught by arity
checking, and a runtime assertion in case the database was edited by hand.

### 6.4 ARG_MAX trimming

```python
def fit_batch(script, tasks, limit=os.sysconf("SC_ARG_MAX")) -> list[Task]
```

Computes the byte length of the rendered argv plus environment the way the
kernel counts it (sum of `len(arg) + 1`, plus env, plus pointer overhead) and
drops tasks from the end of the candidate batch until it fits with a 20 KiB
safety margin. Always keeps the head task; a head task that does not fit alone
is a failure with exit code 126 and a log line explaining why, so it does not
block the queue forever.

## 7. The daemon (`daemon.py`, `runner.py`)

### 7.1 Usage

```
backlogd

Usage:
    backlogd [-t] [--db=<path>] [--poll=<seconds>] [--socket=<path>]
    backlogd (-h | --help)

Options:
    -t                  Echo each command line to stderr as it starts.
    --db=<path>         SQLite database [default: from BACKLOG_DB or the data dir].
    --poll=<seconds>    Seconds between scheduler passes [default: 1].
    --socket=<path>     reserved socket; passed through to the SDK.
```

### 7.2 Startup

1. Resolve paths. Create the logs dir.
2. `fcntl.flock(lock_fd, LOCK_EX | LOCK_NB)` on `<db>.lock`. On
   `BlockingIOError`, print `another backlogd holds <lock>` and exit 1. Keep
   the fd open for the process lifetime; the OS releases it on any exit,
   including a crash.
3. Open the database, apply schema, check version.
4. Startup sweep in one transaction: every `in_progress` task becomes
   `failure` with `exit_code NULL`, `signal NULL`, `pid NULL`,
   `finished_at now`, and a line is appended to each affected task's `log`
   file: `backlogd: orphaned by daemon restart`.
5. Install signal handlers (7.7).
6. Enter the loop.

There is no startup probe of `reserved`. The SDK has no public status call
(`_query_status` is private), and the first launch attempt surfaces
`DaemonNotRunningError` anyway, which is fatal (7.4). With an empty queue a
missing `reserved` goes unnoticed until work arrives, which is harmless. If
operators want an early warning, `reserve-status --json` is the documented
tool and a service unit can run it as a pre-start check.

### 7.3 Loop shape

```python
while not stopping:
    handle_cancels()
    reap()
    if not launch_one():      # launched nothing: head missing or refused
        sleep(poll)
```

One launch per pass on purpose. After a successful launch the loop goes
straight round again, so a queue of small tasks fills the hardware at the
rate of one `reserved` round trip each, and a refusal sleeps.

### 7.4 Claiming the head of the queue

```sql
SELECT * FROM tasks
WHERE state = 'pending'
ORDER BY priority DESC, rowid ASC
LIMIT 1;
```

then, for the batch:

```sql
SELECT * FROM tasks
WHERE state = 'pending' AND type = ? AND cwd = ? AND rowid > ?
ORDER BY priority DESC, rowid ASC
LIMIT ?;          -- max_args - 1
```

**Decision:** batch-mates must share the head's `priority` too, otherwise a
high-priority head could sweep up low-priority tasks ahead of other
high-priority work. Add `AND priority = ?` to the second query.

**Solo tasks.** If the head has `solo = 1`, the batch is the head alone and
the second query is skipped. The second query also carries `AND solo = 0`,
so a solo task is never swept into another head's batch. `solo` is set by
`task resubmit` (8.2) and is how a failed batch gets pulled apart on retry:
the ten members come back as ten single-task runs, the poisonous one fails
alone, and the other nine succeed. It is cleared when the task is
resubmitted again with `--batch`, and it has no effect on a type with
`max_args = 1`.

The reservation is acquired *before* the rows are marked `in_progress`, so a
refusal leaves nothing to undo. After the reservation succeeds, claim with:

```sql
UPDATE tasks
SET state = 'in_progress', pid = ?, log = ?, started_at = ?
WHERE rowid IN (...) AND state = 'pending';
```

and compare `rowcount` to the batch size. A mismatch means a CLI `clear` or
`cancel` raced us between select and update. Kill the just-started child,
release the reservation, and go round again. This is rare and cheap, and it
keeps the invariant that a running process always corresponds to
`in_progress` rows.

**Order of operations on a launch**, with what is undone on failure at each
step:

| Step | On failure |
|------|------------|
| 1. select head and batch | nothing |
| 2. `fit_batch` | head alone too big: mark head failure, exit 126, continue |
| 3. enter `with Reservation(...)` | `ReservationError` (not daemon-gone): sleep, continue. `DaemonNotRunningError`: fatal (7.7) |
| 4. open log, write command line | leave the `with`, mark batch failure 126 |
| 5. `reservation.popen(...)` | `FileNotFoundError`: leave the `with`, mark failure 127. `PermissionError`: same, 126 |
| 6. leave the `with` | nothing; the child now holds the only lease copy |
| 7. claim rows | rowcount mismatch: kill child, continue |
| 8. append to `running` | nothing |

### 7.5 Launching one batch (`runner.py`)

```python
@dataclass
class Running:
    tasks: list[Task]
    child: subprocess.Popen
    log: IO[bytes]
    cancel_sent_at: float | None = None
```

There is no reservation field. `runner.launch(type, batch, trace) -> Running`:

1. `argv = script.render(type.script, batch[0].args, [a for t in batch for a in t.args])`.
2. `base_env = env.for_venv(os.environ, type.venv) if type.venv else dict(os.environ)`.
3. `with Reservation(f"backlog:{batch[0].id}", *constraints.parse(type.requirements)) as r:`
   - Open the log at a provisional name `<head id>.pending.log` and write
     `shlex.join(argv) + "\n"` as its first line; if `trace`, write the same
     to stderr.
   - `child = r.popen(argv, env=base_env, cwd=batch[0].cwd, stdin=DEVNULL, stdout=log, stderr=STDOUT, process_group=0, preexec_fn=env.pdeathsig)`.
   - `os.rename` the log to `<head id>.<child.pid>.log`. The child holds the
     open descriptor, so the rename does not disturb it.
4. Leaving the `with` closes the daemon's copy of the lease. The child's
   inherited copy keeps the reservation alive until it exits.
5. Return the `Running`.

Details of the `popen` call:

- `process_group=0` gives the child its own group so `os.killpg` reaches
  grandchildren. It is the 3.11 replacement for `start_new_session` when we
  do not need a new session.
- `preexec_fn` is only set on Linux. It calls
  `ctypes.CDLL(None).prctl(1, SIGKILL)` (`PR_SET_PDEATHSIG` is 1). On macOS
  it is `None`. `preexec_fn` is not thread safe; the daemon is single
  threaded, which is part of why.
- `env=` goes through `child_env`, which layers the lease variables on top
  of the venv variables, so `CUDA_VISIBLE_DEVICES` wins over anything in the
  daemon's environment.

Log naming by pid is what makes retries legible: a task that failed, was
resubmitted, and failed again has two files, and `task logs --all` shows
both.

The exit code is the only signal the daemon reads from a worker, and for a
batch it is the only one there is. The README states the contract (a
worker must exit non-zero if any input failed) and names `whisper` as a tool
that breaks it. The daemon does not inspect output files or logs to
second-guess a zero exit; doing so would need per-type knowledge the tool
does not have.

### 7.6 Reaping and restart detection

For each `Running` whose `child.poll()` is not `None`:

1. `rc = child.returncode`. If `rc < 0`: `signal = -rc`, `exit_code = NULL`.
   Else `exit_code = rc`, `signal = NULL`.
2. Decide each task's new state:
   - `cancel_requested` set: `cancelled`.
   - else, if any batch-mate had `cancel_requested`: `pending` (clear `pid`
     and `started_at`; keep `log` so the partial run can be read).
   - else `success` if `rc == 0`, otherwise `failure`.
3. Write all rows in one transaction, with `finished_at` and `pid NULL`.
4. Close the log, remove from `running`. Nothing to release: the child's
   exit already closed the last lease copy.

**Restart detection.** The README makes a `reserved` restart fatal, because
after one the daemon's ledger is empty while our children still occupy
hardware, and the next launch would collide. Since `backlogd` delegates every
task lease to its child, it holds nothing it could `check()`. So at startup
it acquires one **sentinel** reservation, `Reservation("backlogd", DeviceConstraint("cpu"))`
with no RAM or compute, and keeps that one open for its lifetime. Each pass
calls `check()` on it. `ReservationExpiredError` means `reserved` restarted:
go to 7.7 with exit code 1. The sentinel is the only `check()` call in the
program; task leases are never checked, since the child's exit releases them
regardless. The cost is one zero-size entry named `backlogd` in
`reserve-status`. **Assumption to confirm with the reserved team:** a
constraint with no resources is accepted by the solver and the daemon.

### 7.7 Cancellation and shutdown

`handle_cancels()` queries `SELECT rowid FROM tasks WHERE state='in_progress' AND cancel_requested=1`.
For each `Running` that contains one of those rows and has no
`cancel_sent_at`: `os.killpg(child.pid, SIGTERM)` and record the time. If a
`Running` has had `cancel_sent_at` for more than `kill_grace` seconds
(default 10, not a flag in v1) and is still alive: `os.killpg(child.pid, SIGKILL)`.
The reap pass then handles it like any other exit.

**Shutdown** on `SIGTERM` or `SIGINT`, or on a fatal `reserved` error:

1. Set `stopping`. Stop launching.
2. `SIGTERM` every running process group.
3. Wait up to `kill_grace`, polling, then `SIGKILL` the survivors.
4. Reap normally, which records exit codes and marks tasks `failure` (they
   were not cancelled by a user) unless a cancel was pending.
5. Close the sentinel and the lock, exit 0 for a signal, 1 for a `reserved`
   failure. Task leases need nothing: the killed children closed them.

Step 4 is why a clean shutdown leaves no `in_progress` rows and the startup
sweep only ever sees real crashes.

`SIGHUP` is ignored in v1. There is nothing to reload: types are read from the
database on every pass.

### 7.8 What the daemon never does

- It never reads or writes a task that is not `pending` or `in_progress`,
  except in the startup sweep.
- It never touches the filesystem outside the data dir and the task's `cwd`.
- It never runs a shell. `argv` goes to `Popen` as a list.

## 8. The CLI (`cli.py`)

### 8.1 docopt document

docopt-ng handles the subcommand tree in one document. Two things were
checked against docopt-ng 0.9.0 before writing this:

- `[--] [<args>...]` works as hoped: `backlog task create transcribe audio/*.wav`
  parses, and `backlog task create transcribe -- --weird -x` delivers
  `--weird` and `-x` as arguments. Without `--`, an argument that starts
  with `-` is a usage error, which is the right behaviour.
- `-0` is not recognised as an option. docopt-ng parsed it as the `<type>`
  positional. So the flag is `--null`, which is GNU xargs's long spelling of
  `-0`. The README is updated to match.

The `-- <script>` tail of `type create` is still split off before docopt
sees it, the way `reserve` does, so a script that itself contains `--` or
anything option-shaped is stored verbatim.

Options are written explicitly in each pattern and placed before the
positionals, rather than using docopt's `[options]` shorthand. The shorthand
would accept every option on every command and push validation into our
code; explicit lists let docopt reject `task status --venv=x` for us. Where a
positional could begin with a dash, `[--]` precedes it.

```
backlog

Usage:
    backlog type create [--replace] [--priority=<p>] [-n <max>] [--arity=<k>] [--venv=<dir>] <name> <requirements>
    backlog type list
    backlog type show <name>
    backlog task create [--null] <type> [--] [<args>...]
    backlog task status [--success|--failure|--pending|--in-progress|--cancelled] <type>
    backlog task clear  [--success|--failure|--pending|--cancelled] <type>
    backlog task resubmit [--failure|--cancelled] [--batch] <type>
    backlog task resubmit [--batch] <id>...
    backlog task cancel [--pending|--in-progress] <type>
    backlog task cancel <id>...
    backlog task logs [--all] <id>
    backlog (-h | --help)
    backlog --version

Append -- <script...> to `type create`.

Options:
    --db=<path>         SQLite database [default: from BACKLOG_DB or the data dir].
    --replace           Replace an existing type instead of failing.
    --priority=<p>      Integer priority, higher first [default: 0].
    -n <max>            Tasks per invocation, like xargs -n [default: 1].
    --arity=<k>         Arguments per task [default: highest @N in the script, or 1].
    --venv=<dir>        Directory containing bin/python for the script.
    --null              Read NUL-separated arguments from stdin, like xargs -0.
    --all               Print every run's log, oldest first, not just the latest.
    --batch             Let resubmitted tasks be batched again instead of running alone.
```

`type list` and `type show` are not in the README. **Decision:** include
them; without `type show` there is no way to see what script a type runs, and
they are twenty lines. Add them to the README when they land.

Pre-splitting rule in `main`: if `sys.argv[1:3] == ["type", "create"]`, find
the first `--`; everything before goes to docopt and everything after is the
script, which must be non-empty. For every other command the whole argv goes
to docopt, and `task create` reads `<args>` from the parse result, falling
back to stdin when it is empty.

### 8.2 Command semantics

**`type create`**

1. `constraints.parse(requirements)` to validate.
2. `script.resolve_arity(tail, args["--arity"])` and the validation in 6.2.
3. `--venv`: `os.path.abspath`; require `<dir>/bin/python` to exist.
4. `-n`: integer >= 1.
5. Transaction: if the name exists and not `--replace`, exit 1 with
   `type 'x' exists; use --replace`. With `--replace`: `UPDATE types`, then
   `UPDATE tasks SET priority=? WHERE type=? AND state='pending'`.

**`task create`**

1. Load the type; unknown type is exit 1.
2. Collect inputs: `<args>` if non-empty; otherwise stdin split on `\n`
   (trailing newline tolerated, empty lines dropped) or on `\0` with
   `--null`.
3. Chunk by `type.arity`. A remainder is exit 1 with
   `N inputs do not divide into tasks of M arguments` and no writes.
4. `cwd = os.getcwd()`.
5. One transaction for all tasks: insert each with a fresh `uuid4`,
   `state = 'pending'`, and the type's current priority. Print
   `<short id>  <args>` per task created.

There is no duplicate check. Two identical submissions are two tasks. The
only all-or-nothing rule is the chunking remainder in step 3, so a glob that
does not divide evenly submits nothing rather than most of the work.

**`task status`**

Query by type and optional state, ordered by `priority DESC, rowid ASC` for
pending and by `submitted_at` otherwise. Print through `format.table`:
short id, args joined by a space (shell-quoted if they contain whitespace),
state (`pending (solo)` when `solo = 1`), then `exit=N` or `signal=NAME` for
failures only. Exit code 0 even if
the list is empty; exit 1 if the type does not exist.

**`task clear`**

Delete matching rows that are not `in_progress`. Print each deleted row as
status does. **Decision:** when a task is cleared, every log file for it is
deleted: the one in its `log` column and, for a task that was ever a batch
head or ran alone, every `logs/<id>.*.log`. A shared batch log is deleted
only when no remaining row's `log` column names it.

**`task resubmit`**

`failure` or `cancelled` rows (both, if no flag) become `pending` with
`exit_code`, `signal`, `pid`, `started_at`, `finished_at` cleared and
`solo = 1`, so each runs alone on its next attempt (7.4). With `--batch`,
`solo = 0` and the tasks may be batched as usual. `log` is kept so the
previous run stays readable until the next run replaces it. This is the
only retry mechanism in v1 and it is always user-initiated; the daemon never
requeues a failed task by itself.
By id: resolve prefixes (8.3) and apply the same rule; an id in another state
is an error for that id, the rest still proceed, exit 1 if any failed.

**`task cancel`**

By type and state, or by ids. `pending` rows go straight to `cancelled` with
`finished_at`. `in_progress` rows get `cancel_requested = 1` and the command
prints `<id> cancel requested`. **Decision:** `cancel` does not wait for the
daemon to confirm; `status` shows the change on the next pass.

**`task logs`**

Resolve the id and copy the file in its `log` column to stdout. With
`--all`, glob `logs/<id>.*.log`, sort by file mtime, and print each with a
`==> <name> <==` header, so every run of a task is visible. A task that has
never run has no log: print `no log yet` and exit 1.

### 8.3 Id prefixes

`db.resolve_id(prefix)` runs `SELECT id FROM tasks WHERE id LIKE ? || '%'`.
Zero rows: `no task matches 'ab12'`. More than one: `'ab12' is ambiguous`
listing the matches. Exact match wins if the prefix equals a full id. Minimum
prefix length is 4 to avoid accidental matches on a single character.

### 8.4 Exit codes of `backlog`

| Code | Meaning |
|------|---------|
| 0    | done |
| 1    | request refused: unknown type or id, running task, chunking remainder |
| 2    | usage error (docopt) |
| 3    | database locked for longer than the busy timeout |

## 9. Output formatting (`format.py`)

One function, `table(rows: list[list[str]]) -> str`, left-aligns columns to
the widest cell with two spaces between. No colour, no unicode box drawing,
so output pipes cleanly into `grep` and `awk`. Short ids are the first eight
characters of the UUID.

## 10. Service files (`deploy/`)

**systemd user unit** (`~/.config/systemd/user/backlogd.service`):

```
[Unit]
Description=backlog task daemon
After=reserved.service
Requires=reserved.service

[Service]
ExecStart=%h/.local/share/backlog/env/bin/backlogd
Restart=on-failure
RestartSec=5
KillMode=mixed
TimeoutStopSec=30

[Install]
WantedBy=default.target
```

`KillMode=mixed` sends `SIGTERM` to the daemon only, then `SIGKILL` to the
whole cgroup after the timeout, which matches our shutdown sequence.
`Restart=on-failure` restarts after the exit 1 we use for a `reserved`
restart.

**launchd agent** (`~/Library/LaunchAgents/com.backlog.backlogd.plist`):
`KeepAlive` with `SuccessfulExit false`, `ThrottleInterval 5`,
`ExitTimeOut 30`, `ProgramArguments` pointing at the venv's `backlogd`, and
`EnvironmentVariables` carrying `RESERVED_SOCKET` if the operator set one.
Note in INSTALL that launchd kills only the daemon, so the daemon's own
shutdown handling is what cleans up children on macOS.

## 11. Tests

All tests use `BACKLOG_HOME` pointed at `tmp_path`, so nothing touches the
real data dir.

**`test_constraints.py`**: the adapter only. A good string returns a
one-element list of whatever `parse_device_spec` returned; a bad string
raises `ValueError` with the parser's message and nothing is printed to
stderr. No test asserts anything about the grammar itself.

**`test_script.py`**: inferred arity for each grammar case; `--arity`
above, equal to, and below the inferred value; `render` with arity 2 and
`@@` producing a flat pair list; `@@` in the middle, at
the ends, with `@1`; the `@10` edge; rejection cases; `fit_batch` with a tiny
limit; `render` with batch sizes 1 and 8.

**`test_db.py`**: schema creation, every row of the transition table (legal
and illegal), identical submissions produce distinct rows, prefix resolution,
the claim query's rowcount check, `type create --replace` cascading priority.

**`test_cli.py`**: drive `cli.main(argv)` with captured stdout; the
pre-split rule for `type create`; the `--` form of `task create`; stdin and
`--null` input; chunking remainder submits nothing; submitting the same
glob twice yields twice the tasks; `cancel` on pending versus in_progress;
`logs` before and after a run.

**`test_daemon.py`**: the loop with a fake reservation context manager and
fake `Popen` injected through a small `Backend` protocol
(`reserve(label, constraints) -> ContextManager`, `check_sentinel()`).
Scenarios: refused reservation sleeps and retries the same head; daemon-gone
exits 1; sentinel expiry exits 1; batch assembly stops at a cwd or priority
change; claim rowcount mismatch kills and retries; cancel of a batch member
returns the rest to pending; startup sweep; shutdown marks tasks failure;
126 and 127 on spawn errors; a resubmitted task produces a second log file;
a failed batch of three resubmitted without `--batch` runs as three single
launches and with `--batch` as one; a solo task is never swept into another
head's batch.

**`test_integration.py`**, marked `slow`: start a real `reserved` on a
temporary socket with the cpu-only example config, start `backlogd` as a
subprocess against a temporary database, create a type `type=cpu,ram=64 -- sh -c 'echo @1; exit @1'`
and tasks `0 1 0`, wait for the queue to drain, assert two successes and
one failure with `exit=1`, assert each log's first line is the command and
that `reserve-status` shows only the `backlogd` sentinel once the queue is
idle, then
`SIGTERM` the daemon and assert it exits 0 with no `in_progress` rows. A
second test kills `reserved` mid-run and asserts `backlogd` exits 1 and the
next start's sweep marks the task failed.

## 12. Milestones

Each milestone is mergeable on its own and ends with its tests green.

1. **Skeleton.** `pyproject.toml`, `docopt-ng` fix in `requirements.txt`,
   `paths.py`, `db.py` with schema and connection, `model.py`,
   `constraints.py`, `format.py`. `backlog type create`, `type list`,
   `type show`, `task create` (command-line args only), `task status`.
   Tests: constraints, db, cli basics.
2. **Script engine.** `script.py` complete: grammar, arity, render,
   `fit_batch`. `type create` validates against it. Tests: script.
3. **Daemon, single task.** `daemon.py` and `runner.py` with `-n 1` only:
   lock, sweep, loop, reservation, popen, logs, exit codes, 126 and 127,
   reap, shutdown. `task logs`. Tests: daemon with the fake backend, first
   integration test.
4. **Queue management.** `task clear`, `task resubmit`, `task cancel`
   including the in-progress kill path and the batch-mate rule. Tests: cli
   and daemon cancel scenarios.
5. **Batching and venv.** `-n` greater than 1, `@@`, batch assembly,
   `--venv`, `env.py`. Tests: batch scenarios, a venv integration case that
   runs a script only present in a temporary venv's `bin`.
6. **Stdin input and polish.** `--null` and line input to `task create`,
   `backlogd -t`, `--version`, service files, README updates for `type list`
   and `type show`, INSTALL notes. Second integration test (reserved
   restart).

Rough size: milestones 1 and 2 are a day each; 3 is the largest at two to
three days because it carries the `reserved` integration and the process
lifecycle; 4 through 6 are a day each.

## 13. Open questions

Decisions above are made; these need your call before or during the
relevant milestone.

1. **Priority on tasks or only on types?** The schema copies priority from
   the type. If you later want `task create --priority`, the column is
   already there and only the CLI changes. Leaving it out of v1.
2. **The sentinel reservation** (7.6) assumes `reserved` accepts a
   constraint with no RAM or compute. If it does not, the fallback is for
   `backlogd` to keep its own copy of each task lease and `check()` those,
   which is what an earlier draft of this plan did; it costs the crash
   behaviour described in section 1.
3. **Log retention.** `task clear` deletes logs (8.2). If logs should
   outlive their rows, drop that rule and add a `backlog logs prune` later.
