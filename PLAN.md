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

**Only the standard library plus three packages:**

| Package     | Why                                                        |
|-------------|------------------------------------------------------------|
| `docopt-ng` | Argument parsing for both commands. `reserved` already depends on `docopt-ng>=0.9,<1`, and it is the maintained fork. |
| `reserved`  | Installed from `git+https://github.com/andrewguy9/Reserved.git`. Provides `reserved.sdk`. |
| `parsemonad` | Installed from `git+https://github.com/andrewguy9/parsemonad.git`. Parser combinators for the script grammar (section 6). Pure Python, no dependencies, 3.10+. |

`requirements.txt` lists exactly these three. It used to say `docopt`, which
installs the unmaintained 0.6.2 as `docopt.py` next to the `docopt/` package
that `reserved` pulls in through `docopt-ng`; the two fight over one module
name on upgrade. The line now reads `docopt-ng` and `docopt` is uninstalled
from `env/`.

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
    paths.py          data dir, db path, lock path, log dir, log path, socket path
    db.py             schema, connection factory, every SQL statement
    model.py          State enum, Type and Task dataclasses, transitions
    constraints.py    adapter over reserved's parse_device_spec
    script.py         script grammar (parsemonad), arity, hydration, ARG_MAX trimming
    inputs.py         task create input: argv, stdin, -a, --null, --colsep, chunking
    watch.py          submission or type watcher: progress lines, summary, exit code
    env.py            venv environment, PR_SET_PDEATHSIG preexec
    cli.py            `backlog` entry point (docopt); a socket client, never opens the database
    protocol.py       wire format: newline JSON, tagged model objects, peer_uid()
    policy.py         the single-user policy as pure functions: daemon_uid, admits, launch_refusal
    store.py          the Store interface the CLI programs against; LocalStore over db + logs, scoped to one owner
    server.py         daemon side of the socket: dispatch, Listener for the shell's select loop
    client.py         CLI side: Store over the socket
    machine.py        the daemon's functional core: update(state, view, event) -> (state, commands)
    daemon.py         `backlogd` entry point (docopt) and the imperative shell around machine.update
    runner.py         launch one batch: reservation, popen, log header
    format.py         status table rendering
  tests/
    test_constraints.py
    test_script.py
    test_db.py
    test_cli.py
    test_inputs.py
    test_watch.py
    test_paths.py          discovery order, private modes, schema migration
    test_protocol.py       wire format, peer_uid, dispatch, the real listener
    test_policy.py         the policy's pure functions
    test_machine.py        the functional core: events in, commands out, no IO
    test_integration.py    the shell, end to end against a real reserved (cpu-only config)
```

`pyproject.toml` declares two console scripts:

```toml
[project.scripts]
backlog  = "backlog.cli:main"
backlogd = "backlog.daemon:main"
```

Only `script.py` imports `parsemonad`. The CLI never imports `reserved`. Only `daemon.py` and `runner.py` do, so
`backlog task status` works on a machine where `reserved` is not running.
`machine.py` imports neither `reserved`, `sqlite3`, `subprocess` nor
`signal`; see 7.3.

## 3. Paths

`paths.py` resolves everything from one root, so tests can redirect it with
one environment variable.

| Item     | Default                                   | Override |
|----------|-------------------------------------------|----------|
| data dir | `~/.backlog`                              | `BACKLOG_HOME` |
| database | `<data dir>/backlog.db`                   | `--db` on `backlogd`, or `BACKLOG_DB` |
| lock     | `<database>.lock`                         | derived from the database path |
| logs     | `<directory of database>/logs/<task id>.<pid>.log` | derived from the database path |
| socket   | `<data dir>/backlogd.sock` | `--listen` on `backlogd`, `--socket` on `backlog`, or `BACKLOG_SOCKET` |

The database, lock and logs are the daemon's alone (8.0). The CLI knows only
the socket.

**Decision: `~/.backlog`, not `$XDG_DATA_HOME/backlog`.** The directory's
contents are executed, so it has the requirements of `~/.ssh`: every
ancestor unwritable by other accounts (section 3, Permissions). The home
directory is kept that way on every distribution because `sshd` under
StrictModes refuses otherwise; `~/.local/share` is not. Ubuntu and Debian
give each account a private group and a 002 umask, so `~/.local` and
`~/.local/share` are `0775` and the XDG default would be refused on the
first run on the most common hosts. Judging whether a group is private would
need account enumeration, which is slow and incomplete under LDAP, so the
daemon judges by mode and ownership alone and lives where that judgement
passes. The same path on macOS and Linux; the venv is code, not state, and
may stay under `~/.local/share`.

**Decision: one daemon per user, so one place to look.** There is no
machine-wide location that wins over the per-user one; under the single-user
policy (8.0) a daemon serves only the account it runs as, so a shared path
would be a daemon nobody else could use. Anything else is explicit:
`BACKLOG_HOME` or `BACKLOG_DB` for the data, `BACKLOG_SOCKET`, `--listen`
or `--socket` for the socket.

**Permissions** (`paths.ensure_dirs`, `server.Listener`): state and socket
directories must be owned by the daemon and private (`0700` or stricter).
The database, lock and SQLite journal files must be regular files owned by
the daemon with no group or other access (`0600` or stricter); symlinks and
unsafe existing modes are rejected. The socket is created `0600`, and the
CLI verifies the server's uid before sending a request. Existing modes are
never silently changed. Every directory and symlink component on the spelled
and resolved path must be owned by root or the daemon's uid; those identities
are inside the policy's trust boundary.

## 4. Data model

### 4.1 Schema

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);                                 -- holds schema_version = 4

CREATE TABLE IF NOT EXISTS types (
    name         TEXT    NOT NULL,
    requirements TEXT    NOT NULL,  -- raw DSL string, re-parsed by the daemon
    script       TEXT    NOT NULL,  -- JSON array of strings
    arity        INTEGER NOT NULL,  -- -N, or derived from the script
    priority     INTEGER NOT NULL DEFAULT 0,
    max_args     INTEGER,           -- -n: arguments per command line; NULL with -m
    fill         INTEGER NOT NULL DEFAULT 0,  -- 1: -m, as many as fit ARG_MAX
    venv         TEXT,              -- absolute path or NULL
    uid          INTEGER NOT NULL DEFAULT -1,  -- the owner, from the socket's peer credentials (8.0)
    created_at   TEXT    NOT NULL,  -- ISO 8601 UTC
    PRIMARY KEY (uid, name)
);

CREATE TABLE IF NOT EXISTS submissions (
    id           TEXT PRIMARY KEY,   -- uuid4; the handle task create prints with --async
    type         TEXT NOT NULL,
    cwd          TEXT NOT NULL,
    uid          INTEGER NOT NULL DEFAULT -1,  -- the submitter, from the socket's peer credentials (8.0)
    user         TEXT NOT NULL DEFAULT '',     -- that uid's name at submission time, resolved by the daemon
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    rowid            INTEGER PRIMARY KEY AUTOINCREMENT, -- internal only
    id               TEXT    NOT NULL UNIQUE,      -- uuid4, hex with dashes; the only identity
    submission       TEXT    NOT NULL REFERENCES submissions(id),
    type             TEXT    NOT NULL,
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
    uid              INTEGER NOT NULL DEFAULT -1, -- the owner, copied from the submission
    submitted_at     TEXT    NOT NULL,
    started_at       TEXT,
    finished_at      TEXT
);

CREATE INDEX IF NOT EXISTS tasks_queue
    ON tasks (state, priority DESC, rowid ASC);
CREATE INDEX IF NOT EXISTS tasks_submission
    ON tasks (submission);
```

Notes on the schema:

- **The UUID is the only identity.** There is no unique constraint on
  `(type, args)` and no `--replace` for tasks. Submitting the same arguments
  twice makes two rows, both run, and the user removes mistakes with `cancel`
  or `clear`. This avoids choosing whether `cwd` is part of a task's
  identity, a question with no right answer. `args` is still stored as
  canonical JSON (`json.dumps(list, separators=(",", ":"), ensure_ascii=False)`)
  so it round-trips exactly.
- **A submission is one `task create`.** It exists so a watcher has
  something to attach to and so `--submission=<id>` can select exactly the
  tasks one command made. It carries no state of its own; "finished" means
  every task in it is in a terminal state. Clearing the last task of a
  submission deletes the submission row.
- **`max_args` and `fill`** carry `-n` and `-m`. Tasks per invocation is
  `max_args // arity` when `max_args` is set, unbounded when `fill` is set,
  and 1 when neither is (the default, `max_args = arity`, stored explicitly
  so the daemon never has to special-case it).
- **`priority` is copied onto the task** at submit time so the queue query is
  a single index scan with no join. `type create --replace` updates pending
  tasks' priority in the same transaction so the copy never goes stale.
- **`uid` is on types and tasks, not only submissions.** A type's owner is
  whoever created it; a task's owner is its submitter, copied at submit time
  for the same reason as priority: the batch query and the scoped Store
  queries (8.0) match on it without a join, and a row carries its owner
  wherever it goes. `-1` means no owner was recorded, which the policy treats
  as belonging to nobody.
- **Type names belong to a uid.** `(uid, name)` is the key, so two accounts
  may each define `transcribe`. A submission resolves its type under its
  submitter's uid, and the scheduler resolves it under the daemon's uid.
  The name-only foreign keys from submissions and tasks to types are dropped
  by choice, not necessity: SQLite would accept `FOREIGN KEY (uid, type)
  REFERENCES types(uid, name)`, but a type that vanishes under a pending task
  is already a handled case (7.4, exit 126) and ownership is checked at
  submission and at launch, so the constraint would buy nothing. The
  task-to-submission foreign key remains.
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
- **Schema versioning:** `meta.schema_version`. Version 4 is current:
  version 2 added `uid` and `user` to submissions, version 3 added `uid` to
  types and tasks, and version 4 changed the type key to `(uid, name)`.
  Version 4 rebuilds the referenced tables transactionally and copies named
  columns to preserve IDs and owners across old physical column orders.
  Older databases are migrated forward in process on open, with `-1` for
  every owner column they lacked; a newer schema is refused.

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

**Parameter binding.** Every statement binds with named placeholders
(`:name`) from a dict, never `?` with a positional sequence, so each value
is labelled at the call site and a column/value mismatch is visible. `IN`
lists go through `db._in(name, values)`, which generates `:name0, :name1, ...`
and the matching dict. `executemany` takes a list of dicts.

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

## 6. Scripts, arguments and parameters (`script.py`)

The parameter language is GNU parallel's, with parallel's meanings. Users
already know it, and it covers the derived-output-name case (`out/{/.}.txt`)
that a bare positional scheme does not. The README calls these
"placeholders", parallel's user-facing word; the code uses the terms below.

### 6.1 Terminology and types

| Term | Type | Meaning |
|------|------|---------|
| script | `Script = list[Argument]` | the argv template after `--` on `type create` |
| argument | `Argument = list[Text \| Parameter]` | one argv element, parsed into parts |
| text | `Text(s: str)` | literal characters |
| parameter | `Parameter(number: int \| None, rule: RewriteRule)` | `{}`, `{2/.}` and friends |
| rewrite rule | `RewriteRule` enum with `apply(path) -> str` | what to do to the input before splicing it in |
| hydrate | `hydrate(script, batch) -> list[str]` | apply the rules to a batch's inputs; the result is the subprocess argv |

A parameter is `{`, an optional number, an optional rewrite rule, `}`:

| Rule | Spelling | `apply` |
|------|----------|---------|
| `NO_CHANGE` | | identity |
| `REMOVE_EXT` | `.` | drop the last extension of the basename: `dir/a.tar.gz` -> `dir/a.tar`; `dir/a` unchanged; a leading dot (`.bashrc`) is not an extension |
| `BASENAME_ONLY` | `/` | `os.path.basename` |
| `DIRNAME_ONLY` | `//` | `os.path.dirname`, or `.` when there is none |
| `BASENAME_REMOVE_EXT` | `/.` | basename, then drop the extension |

The number is `[1-9][0-9]*` with no upper bound, as in parallel. `number`
is `None` for the `{}` forms, which mean "the argument(s) of the invocation",
and `N` for the positional forms, which mean "the task's N-th argument".

Anything in braces that is not exactly a parameter is literal text:
`{x}`, `{0}`, `{01}`, `{ }`, `{..}`, `a{b` and `awk '{print $1}'` all parse
as `Text`. The leftmost `{` that begins a valid parameter wins, so `{{}}` is
`Text("{")`, `Parameter(None, NO_CHANGE)`, `Text("}")`. There is no escape
for a literal `{}`; parallel's `-I` is out of scope for v1 and the help text
says so. Parsing an argument never fails.

### 6.2 Grammar, on parsemonad

The grammar is written with `parsemonad` combinators rather than regex
scanning, so the result is a typed structure the rest of the module can
pattern-match on, and so the grammar has one definition that reads like the
table above.

```python
_rule       = either(literal("//") -> DIRNAME_ONLY, literal("/.") -> BASENAME_REMOVE_EXT,
                     literal("/")  -> BASENAME_ONLY, literal(".") -> REMOVE_EXT)
_opt_rule   = optional(_rule, lambda: NO_CHANGE)
_number     = adapt(int, regex(r"[1-9][0-9]*"))
_opt_number = optional(_number, lambda: None)
_parameter  = attempt(adapt(Parameter, chain(literal("{"), _opt_number, _opt_rule, literal("}"))))
_text       = adapt(Text, regex(r"[^{]+|\{"))
_argument   = chain(zero_or_more(either(_parameter, _text)), eof)
```

Longest spellings come first in `_rule` so `//` and `/.` are not eaten by
`/`. Adjacent `Text` parts are merged after the parse.

**`attempt` is the one piece parsemonad does not supply.** Its `either`
follows Parsec: a branch that consumed input before failing is a committed
error, not a reason to try the next alternative. So `chain(literal("{"),
...)` on `{x}` consumes the `{`, fails on `x`, and `either` never reaches
`_text`. `attempt(p)` runs `p` and, on failure, reports a generic error at
the branch's own start position with no cause chain, which makes
`made_progress` false and lets `either` move on. The cause must be dropped,
not wrapped, because `made_progress` reads the deepest frame of `.cause`.
Losing the inner trace costs nothing here: the argument grammar is total, so
no parse error ever reaches a user. It lives in `script.py` for now; see
section 13 on moving it into `parsemonad`.

A 27-case table in `test_script.py` fixes the grammar: the ten parameter
forms, text around and between parameters, the empty argument, every
"braces but not a parameter" case above, and the three leftmost-wins cases.

### 6.3 Two passes

`parsemonad` parses lists as readily as strings, so the module is two
parsers, not a parser and a pile of checks.

**Pass one, per argument**: `parse_argument(str) -> Argument` is the
grammar above; `parse_script(argv) -> Script` maps it over the list. This
runs once at `type create`, and again in the daemon at every launch from the
stored argv, so a type outlives changes to the module.

**Pass two, over the script**: a parser whose alphabet is arguments,
using `matches(pred)` over the `list[Argument]` store, that refines a
`Script` into one of two shapes:

- `SingleScript(arity)`: one task per invocation. Every positional
  parameter has `number <= arity`. Any mix of text and parameters within an
  argument is allowed.
- `BatchScript`: several tasks per invocation. The language is
  `text* standalone (text | standalone)* eof`, where `standalone` is an
  argument consisting of exactly one `{}`-form parameter. That rule encodes
  all of 6.4's batching constraints at once: no positional parameters, no
  `pre-{}`, and at least one `{}`.

Pass two's failures carry an offset that is an argument index, so the error
can underline the offending argument in the shlex-joined script. parsemonad's
`format_error` draws carets for string sources only; a few lines of ours do
it for argv. `hydrate` is then defined per refined type and has no runtime
asserts: an embedded `{}` with a batch cannot reach `BatchScript`, and `{3}`
cannot reach a `SingleScript` built for arity 2. The current prototype
realises pass one in full and pass two as predicates (`validate`) over the
parsed parts with asserts in `hydrate`; converting it to the refined types is
mechanical.

### 6.4 Arity and batching rules

```python
def inferred_arity(script: Script) -> int
def resolve_arity(script: Script, declared: int | None) -> int
def tasks_per_invocation(arity, max_args, fill) -> int | None
```

`inferred_arity` is the highest `number` in any parameter, or 1 if the script
uses only `{}` forms or no parameters at all (a parameter-free script still
gets one argument per task and ignores it, as parallel does). `resolve_arity`
returns `declared` (`-N`) when given, else the inferred value. `-N` below the
inferred arity is an error, since a positional would have nothing to refer
to. `-N` exists for workers whose arguments come in groups but whose script
only uses `{}`: `upscale.py (<src> <dst>)...` is `-N 2 -n 20 -- python
upscale.py {}`, and `{}` lays the batch out flat as `src1 dst1 src2 dst2 ...`.

`tasks_per_invocation` is `max_args // arity`, or `None` (unbounded) with
`-m`. Validation at type create:

- `-n` not a multiple of the arity: error.
- `-n` and `-m` together: error.
- Batching (`tasks_per_invocation > 1` or `-m`) requires the script to parse
  as a `BatchScript` (6.3). The three ways to fail, each with its own
  message: a positional parameter (there is no single task for `{1}` to
  name; parallel's `-X` would allow it, see section 13); a `{}` embedded in
  text such as `pre-{}` (it expands to several arguments and cannot be
  spliced into text); no `{}` at all (the extra tasks would be dropped
  silently).

### 6.5 Hydration

```python
def hydrate(script: Script, batch: list[list[str]]) -> list[str]
```

`batch` is the argument lists of the tasks in the invocation, head first.
Let `flat` be their concatenation. For each argument of the script:

- A standalone `{}`-form parameter emits one string per item of `flat`,
  with the rule applied to each.
- Otherwise the argument's parts are concatenated: `Text` as is, `{N...}`
  as `rule.apply(batch[0][N-1])`, and a `{}`-form as `rule.apply(flat[0])`
  (a `SingleScript`, so `len(flat) == 1`).

`hydrate` is pure and total on a refined script.

### 6.6 ARG_MAX trimming

```python
def fit_batch(script, batch_args, env=os.environ, limit=os.sysconf("SC_ARG_MAX")) -> int
```

Returns how many tasks of `batch_args` fit. It computes the byte length of
the hydrated argv plus environment the way the kernel counts it (sum of
`len(arg) + 1`, plus env, plus pointer overhead) and drops tasks from the end
until it fits with a 20 KiB safety margin. With `-m` this is what sets the
batch size; with `-n` it only ever shrinks it. It always keeps the head task;
a head task that does not fit alone is a failure with exit code 126 and a log
line explaining why, so it does not block the queue forever.

## 7. The daemon (`machine.py`, `daemon.py`, `runner.py`)

### 7.1 Usage

```
backlogd

Usage:
    backlogd [-t] [--db=<path>] [--listen=<path>] [--poll=<seconds>] [--socket=<path>] [--kill-grace=<seconds>]
    backlogd (-h | --help)

Options:
    -t                  Echo each command line to stderr as it starts.
    --db=<path>         SQLite database [default: from BACKLOG_DB or the data dir].
    --listen=<path>     Socket the `backlog` CLI connects to [default: BACKLOG_SOCKET or the private data dir].
    --poll=<seconds>    Seconds between scheduler passes [default: 1].
    --socket=<path>     reserved socket; passed through to the SDK.
    --kill-grace=<seconds>
                        Seconds between SIGTERM and SIGKILL on cancel or
                        shutdown [default: 10].
```

### 7.2 Startup

1. Resolve paths. Create the logs dir.
2. `fcntl.flock(lock_fd, LOCK_EX | LOCK_NB)` on `<db>.lock`. On
   `BlockingIOError`, print `another backlogd holds <lock>` and exit 1. Keep
   the fd open for the process lifetime; the OS releases it on any exit,
   including a crash.
3. Open the database, apply schema, check version.
4. Startup sweep in one transaction: each `in_progress` task owned by the
   daemon's uid becomes
   `failure` with `exit_code NULL`, `signal NULL`, `pid NULL`,
   `finished_at now`, and a line is appended to each affected task's `log`
   file: `backlogd: orphaned by daemon restart`.
5. Install signal handlers (7.7).
6. Enter the loop.

There is no startup probe of `reserved`. The SDK has no public status call
(`_query_status` is private), and the first launch attempt surfaces
`DaemonNotRunningError` anyway, which is fatal (7.4). With an empty queue a
missing `reserved` goes unnoticed until work arrives, which is harmless. If
you want an early warning, `reserve-status --json` is the documented tool.

### 7.3 Functional core, imperative shell

The daemon is a state machine, not a loop with decisions in it. Every
mechanical trigger becomes an **event**, every decision is made by one pure
function, and every effect is a **command** that the shell performs.

```python
# machine.py
def update(state: Machine, view: View, event: Event, now: float) -> tuple[Machine, list[Command]]
```

`machine.py` imports nothing from `sqlite3`, `subprocess`, `signal` or
`reserved`. Its vocabulary:

| Events (in) | Produced by |
|-------------|-------------|
| `Tick` | the timer, and after any wakeup |
| `ChildExited(pid, status)` | `Popen.poll()` after SIGCHLD |
| `Launched(batch, pid, log_path)` / `Refused(batch)` / `SpawnFailed(batch, code, log_path)` / `ReservedGone(reason)` | the result of a `ReserveAndSpawn` command |
| `Claimed(pid)` / `ClaimFailed(pid)` | the result of a `Claim` command |
| `PendingFailed(batch)` | the result of a `FailPending` command |
| `SentinelExpired(reason)` | `sentinel.check()` |
| `StopRequested` | SIGTERM or SIGINT |

| Commands (out) | Performed by the shell as |
|----------------|---------------------------|
| `ReserveAndSpawn(type, batch)` | `runner.launch` (7.5) |
| `Claim(batch, pid, log_path)` | `db.try_claim` |
| `Finish(outcomes)` | `db.finish` |
| `FailPending(batch, code, log_path?, note?)` | write a `<id>.spawn.log` if needed, then `db.fail_pending` |
| `Signal(pid, sig)` | `os.killpg` |
| `Log(msg)` | stderr |
| `Exit(code)` | leave the loop |

The **view** is the database as `update` needs to see it, read by the shell
immediately before each call: the head of the queue and its type, one
batch's worth of the head's candidate batch-mates (7.4; `machine.mates_limit`
says how many, so the shell never reads more than it can launch), the rowids of `in_progress` rows with a cancel
pending, and the current rows of every running batch member. Reads come in
through the view; writes go out as commands. The database is never touched
from inside `update`.

The **state** is small: running batches keyed by pid (each with its tasks,
log path, whether the claim has been confirmed, when SIGTERM was sent, and an
exit status that arrived before the claim result), plus `launching`
(a `ReserveAndSpawn` is outstanding), `refused` (wait for a tick or a child
exit before asking again), `stopping`, `fatal`, and the time the shutdown
SIGTERM went out. ARG_MAX accounting is configuration on the state: the
environment children will get and the limit to fit under.

The **shell** (`daemon.py`) is a while loop:

```python
with runner.sentinel() as sentinel:
    while True:
        for ev in events(sentinel):      # StopRequested?, SentinelExpired?, ChildExited..., Tick
            step(ev)                     # update, perform commands, feed results back until quiet
        wait()                           # select() on a self-pipe fed by SIGCHLD/SIGTERM, timeout = poll
```

`step` re-reads the view before every `update` call, so a command that
changes the database (a claim, a finish) is visible to the very next
decision. The shell decides nothing: it does not know what a cancel is, what
exit code means failure, or when to launch.

Why this shape: the tests for ordering bugs (a child exiting before its claim
is confirmed, a stop arriving while a reservation is in flight, a mate
cancelled between launch and exit) are each a few lines calling `update`,
and none of them needs a fake `reserved`. Everything stateful is tested once,
against the real thing (section 11).

**Launch pacing.** `Tick` launches at most one batch, but a `Claimed` or
`PendingFailed` result immediately tries the next head, so a queue of small
tasks fills the hardware at the rate of one `reserved` round trip each. A
`Refused` sets `refused` and nothing is tried again until the next tick or
the next child exit, whichever comes first; a child exit is exactly when
capacity came back.

### 7.4 Claiming the head of the queue

```sql
SELECT * FROM tasks
WHERE state = 'pending' AND uid = :uid
ORDER BY priority DESC, rowid ASC
LIMIT 1;
```

then, for the batch:

```sql
SELECT * FROM tasks
WHERE state = 'pending' AND type = ? AND cwd = ? AND uid = ? AND rowid > ?
ORDER BY priority DESC, rowid ASC
LIMIT ?;          -- tasks_per_invocation - 1, or no LIMIT with -m
```

**Decision:** batch-mates must share the head's `priority` too, otherwise a
high-priority head could sweep up low-priority tasks ahead of other
high-priority work. Add `AND priority = ?` to the second query.

**Decision:** the head, type, mates, claim, completion, failure, cancellation
checks and startup sweep all use the daemon's uid. Foreign and legacy rows
remain untouched. A batch is one process with one identity, so its members
must have one owner; the launch policy (8.0) then checks the batch again.

**Solo tasks.** If the head has `solo = 1`, the batch is the head alone and
the second query is skipped. The second query also carries `AND solo = 0`,
so a solo task is never swept into another head's batch. `solo` is set by
`task resubmit` (8.2) and is how a failed batch gets pulled apart on retry:
the ten members come back as ten single-task runs, the poisonous one fails
alone, and the other nine succeed. It is cleared when the task is
resubmitted again with `--batch`, and it has no effect on a type that does
not batch.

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

**Order of operations on a launch**, as events and commands:

| Step | Event or command | On failure |
|------|------------------|------------|
| 1 | shell reads the view: head, type, mates | nothing |
| 2 | `update` on `Tick`: `select_batch` applies the policy (8.0), 6.4 and `fit_batch` | type gone or not owned by the daemon, an inconsistent task owner, or head alone too big: `FailPending(126)`; the resulting `PendingFailed` tries the next owned head |
| 3 | command `ReserveAndSpawn`: `runner.launch` enters `with Reservation(...)` | `ReservationError` (not daemon-gone): event `Refused`, wait for a tick or a child exit. `DaemonNotRunningError`: event `ReservedGone`, fatal (7.7) |
| 4 | open log, `reservation.popen(...)` | `FileNotFoundError`: event `SpawnFailed(127)`. `PermissionError`/`OSError`: `SpawnFailed(126)` |
| 5 | leave the `with`; event `Launched(batch, pid, log)` | nothing; the child now holds the only lease copy |
| 6 | command `Claim`; event `Claimed` or `ClaimFailed` | `ClaimFailed`: command `Signal(pid, SIGKILL)`, drop the batch, try the next head |
| 7 | on `Claimed`, try the next head | nothing |

A `ChildExited` that arrives before the `Claimed` is held on the running
entry and recorded when the claim result comes in, so a process that exits
instantly is never lost and a `ClaimFailed` for an already-dead child sends
no signal. The shell performs the claim synchronously right after the launch,
so this ordering does not occur in practice; the machine handles it anyway.

### 7.5 Launching one batch (`runner.py`)

```python
@dataclass
class Spawned:
    child: subprocess.Popen
    log: IO[bytes]
    log_path: str
```

There is no reservation field. `runner.launch(type, batch, dbpath, socket_path, trace) -> Spawned | SpawnFailure`,
with `reserved`'s exceptions propagating to the shell, which turns them into
events (7.3). The shell keeps the `Spawned` keyed by pid; the machine's
`Running` holds only the tasks, pid and log path:

1. `argv = script.hydrate(type.script, [t.args for t in batch])`.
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
5. Return the `Spawned`.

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

The shell polls each child after a SIGCHLD wakes it and sends
`ChildExited(pid, rc)`. `machine.outcomes` then decides, from the view's
current rows for that batch:

1. `rc` is the status. If `rc < 0`: `signal = -rc`, `exit_code = NULL`.
   Else `exit_code = rc`, `signal = NULL`.
2. Decide each task's new state:
   - `cancel_requested` set: `cancelled`.
   - else, if any batch-mate had `cancel_requested`: `pending` (clear `pid`
     and `started_at`; keep `log` so the partial run can be read).
   - else `success` if `rc == 0`, otherwise `failure`.
3. Command `Finish(outcomes)`: one transaction, with `finished_at` and
   `pid NULL`. A member whose row is no longer `in_progress` (cleared under
   us) is skipped.
4. The shell closes the log. Nothing to release: the child's exit already
   closed the last lease copy.

**Restart detection.** The README makes a `reserved` restart fatal, because
after one the daemon's ledger is empty while our children still occupy
hardware, and the next launch would collide. Since `backlogd` delegates every
task lease to its child, it holds nothing it could `check()`. So at startup
it acquires one **sentinel** reservation, `Reservation("backlogd", DeviceConstraint())`,
with no device type, RAM or compute, and keeps that one open for its lifetime.
The constraint names no type because the sentinel wants no hardware, only a
lease to watch: a `reserved` configured with GPUs alone has no `cpu` device
and refuses `DeviceConstraint("cpu")`, which is how the first GPU host found
this out. The shell
calls `check()` on it at every wakeup. `ReservationExpiredError` becomes the
event `SentinelExpired`, which is fatal: go to 7.7 with exit code 1. The sentinel is the only `check()` call in the
program; task leases are never checked, since the child's exit releases them
regardless. The cost is one zero-size entry named `backlogd` in
`reserve-status`. **Confirmed** against reserved 0.1.0: a constraint with no
resources is accepted by the solver and the daemon.

### 7.7 Cancellation and shutdown

On every `Tick` the view carries the rowids of `in_progress` rows with
`cancel_requested = 1`. For each running batch that contains one and has no
`cancel_sent_at`: command `Signal(pid, SIGTERM)` and record the time in the
state. If a batch has had `cancel_sent_at` for more than `kill_grace`
seconds (`--kill-grace`, default 10) and is still running: `Signal(pid, SIGKILL)`.
The eventual `ChildExited` is handled like any other exit.

**Shutdown** on `StopRequested` (SIGTERM or SIGINT), `ReservedGone`, or
`SentinelExpired`:

1. Set `stopping`; no further `ReserveAndSpawn` is issued. If nothing is
   running, `Exit` at once.
2. `Signal(pid, SIGTERM)` for every running batch; record `stop_sent_at`.
3. Each later `Tick` past `kill_grace` sends `SIGKILL` to the survivors.
4. Each `ChildExited` is recorded normally, which marks tasks `failure`
   (they were not cancelled by a user) unless a cancel was pending. When the
   last one is gone: `Exit(0)` for a signal, `Exit(1)` for a `reserved`
   failure.
5. The shell closes the sentinel and the lock. Task leases need nothing:
   the killed children closed them.

A `Launched` that arrives after `stopping` was set (the reservation was in
flight when the stop came) is still claimed, then terminated, so its exit is
recorded like the rest.

Step 4 is why a clean shutdown leaves no `in_progress` rows and the startup
sweep only ever sees real crashes.

`SIGHUP` is ignored in v1. There is nothing to reload: types are read from the
database on every view.

### 7.8 What the daemon never does

- It never reads or writes a task that is not `pending` or `in_progress`,
  except in the startup sweep.
- It never touches the filesystem outside the data dir and the task's `cwd`.
- It never runs a shell. `argv` goes to `Popen` as a list.

## 8. The CLI (`cli.py`)

### 8.0 The CLI is a client

The CLI never opens the database. It connects to `backlogd`'s Unix socket and
every command is a request; the daemon does the sqlite work and the log file
reads on its behalf. Three reasons, in order of weight:

1. **Identity is a kernel fact.** The daemon reads the caller's uid with
   `SO_PEERCRED` (Linux) or `LOCAL_PEERCRED` (macOS) from the accepted
   socket and records it as the owner of every type and submission the
   caller creates, with the name resolved from the passwd database by the
   daemon. The CLI cannot send a uid; the methods do not take one.
   Self-reported identity is wrong for accounting and wrong as the basis of
   any execution policy, and this removes it entirely.
2. **One writer.** Nothing but the daemon touches the database or the logs,
   so they are `0700`/`0600` under the daemon's account and there is no
   shared-sqlite permission story (WAL readers need write access to `-shm`,
   group-writable files, umask coordination) to get right.
3. **A missing daemon is an error, not a hang.** `backlog` exits 3 with
   `backlogd is not running (no daemon at <path>)` instead of a watcher that
   waits forever for nobody.

**Interface** (`store.Store`): the CLI and the watcher are written against a
small set of methods (`get_type`, `put_type`, `create_submission`, `tasks`,
`cancel`, `clear`, `resubmit`, `read_logs`, ...). `store.LocalStore`
implements them on the daemon side over `db` and the logs directory;
`client.Client` implements them over the socket by forwarding the method name
and arguments. `create_submission` and `put_type` on `LocalStore` take the
owner's uid from the connection, so a client calling with `uid=` gets a
`TypeError` back, and every `LocalStore` method passes that uid down to `db`
so a caller sees and touches only its own types, submissions and tasks. A
submission re-reads its type under that uid inside the write transaction;
the client-supplied `Type` cannot designate a foreign type or set priority.

**Wire format** (`protocol.py`): newline-delimited JSON over a stream socket.
Request `{"id", "v", "method", "args", "kwargs"}`, response `{"id", "result"}`
or `{"id", "error": {"type", "message"}}`. `Task`, `Type`, `Submission`,
`ByType`, `BySubmission` travel as `{"__dc__": name, ...fields}`; `State` as
`{"__enum__": "State", "value"}`, tagged in a pre-pass because `json.dumps`
would print a `StrEnum` as a bare string. `DbError`, `SchemaTooNew` and
`IllegalTransition` are re-raised by the client as themselves; anything else
as `client.ServerError`. Only `Store` method names are dispatched; the
daemon-internal `db` functions (`claim`, `finish`, `sweep_orphans`) are not
reachable.

**Where it runs** (`server.Listener`): the shell's `select` (7.3) includes
the listening socket and every client connection. Requests are served inside
`_wait`, synchronously, as the CLI used to serve itself against the database;
the `Tick` that follows every wakeup lets the machine see what changed, which
also means a submission launches at once instead of on the next poll. A
client that connects and sends nothing costs one fd and no time. None of
these descriptors reach a task: the listening socket, accepted connections,
the lock and the SQLite handle are all close-on-exec (Python's default for
sockets and `os.open`, SQLite's `O_CLOEXEC`), and `Reservation.popen` passes
only the lease. A task that could answer the CLI or outlive the lock would be
a hole in the single-user boundary, so the tests pin the flag.

**The single-user policy** (`policy.py`) is the first and so far only
access rule, written as pure functions so it is tested without a socket, a
database or a process, and applied at four points:

0. *Startup*, in `daemon.main`: `policy.startup_refusal(daemon_uid)` must
   return nothing before any file is touched. Root is refused: every task
   would run as root, and root passes every ownership check below, so the
   rest of the policy would be decoration. Nothing in the design needs root.
1. *Admission*, in `server.Listener._accept`: `policy.admits(peer_uid,
   daemon_uid)` is true only for the daemon's own uid. Anyone else is closed
   before a byte is read, and the daemon logs who it was. The socket is
   `0600` as well, so in practice another user never gets that far.
   The CLI independently checks the server's kernel-reported uid before
   sending its request: `policy.server_refusal(server_uid, client_uid)`,
   the mirror of `admits`.
2. *Scope*, in `store.LocalStore` and the daemon's database access: every
   request and every scheduler read or state transition carries the daemon's
   uid. Rows with another owner, or with none, are invisible to the caller
   and are neither selected nor modified by the daemon, even during startup.
3. *Launch*, in `machine.select_batch`: `policy.launch_refusal(batch, type,
   daemon_uid)` must return nothing before a `ReserveAndSpawn` is issued. A
   selected type or task with an inconsistent owner fails with
   `FailPending(126)` and a note saying whose it was. A daemon pointed at a
   database it did not write sees no foreign work and leaves it untouched.
   The shell never decides; it performs and logs.

`policy.daemon_uid()` is the one source of who the daemon is; the shell asks
it once at startup and puts the answer on the `Machine`, the `LocalStore`, and
every `paths` check, which compare against a uid they are handed and never
ask the operating system themselves. The CLI asks the same function for the
uid its daemon must have. Any later policy
(several users on one queue, an administrator role) is a change to this
module and its call sites, and is deliberately not designed here.

### 8.1 docopt document

docopt-ng handles the subcommand tree in one document. Two things were
checked against docopt-ng 0.9.0 before writing this:

- `[--] [<args>...]` works as hoped: `backlog task create transcribe audio/*.wav`
  parses, and `backlog task create transcribe -- --weird -x` delivers
  `--weird` and `-x` as arguments. Without `--`, an argument that starts
  with `-` is a usage error, which is the right behaviour.
- `-0` is not recognised as an option. docopt-ng parsed it as the `<type>`
  positional. So the flag is `--null`, which is also parallel's long spelling
  of `-0`.
- Single-letter options with values (`-N 2`, `-n 20`, `-a file`) parse
  wherever they appear relative to the positionals, so `type create name
  reqs -N 2` and `type create -N 2 name reqs` are both fine.
- A required `-- <script>...` also works, checked later against the same
  docopt-ng: `type create t reqs -- sh -c 'echo --priority $1' -- {}` yields
  the five script tokens verbatim, including the script's own `--priority`
  and its second `--`, and `type create t reqs` or a bare trailing `--` is
  a usage error. The CLI once split the script off before calling docopt
  and the usage line could not show it, which confused the first user.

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
    backlog type create [--replace] [--priority=<p>] [-N <k>] [-n <k> | -m] [--venv=<dir>] <name> <requirements> -- <script>...
    backlog type list
    backlog type show <name>
    backlog task create [--async] [--dry-run] [--null] [-a <file>] [--colsep=<regex>] <type> [--] [<args>...]
    backlog task watch (<type> | --submission=<id>)
    backlog task status [--success|--failure|--pending|--in-progress|--cancelled] (<type> | --submission=<id>)
    backlog task clear  [--success|--failure|--pending|--cancelled] (<type> | --submission=<id>)
    backlog task resubmit [--failure|--cancelled] [--batch] (<type> | --submission=<id>)
    backlog task resubmit [--batch] <id>...
    backlog task cancel [--pending|--in-progress] (<type> | --submission=<id>)
    backlog task cancel <id>...
    backlog task logs [--all] <id>
    backlog submission list [<type>]
    backlog (-h | --help)
    backlog --version

Options:
    --socket=<path>     backlogd's socket [default: BACKLOG_SOCKET, then <data dir>/backlogd.sock].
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
```

`type list` and `type show` are in the README's command reference.

Pre-splitting rule in `main`: if `sys.argv[1:3] == ["type", "create"]`, find
the first `--`; everything before goes to docopt and everything after is the
script, which must be non-empty. For every other command the whole argv goes
to docopt, and `task create` reads `<args>` from the parse result, falling
back to `-a` or stdin when it is empty.

### 8.2 Command semantics

**`type create`**

1. `constraints.parse(requirements)` to validate.
2. `script.parse_script(tail)`, `script.resolve_arity(...)` and the batching validation in
   6.3 and 6.4.
3. `--venv`: `os.path.abspath`; require `<dir>/bin/python` to exist.
4. `-n`: integer >= 1 and a multiple of the arity; default the arity. `-m`
   sets `fill = 1` and `max_args = NULL`.
5. Transaction: if the name exists and not `--replace`, exit 1 with
   `type 'x' exists; use --replace`. With `--replace`: `UPDATE types`, then
   `UPDATE tasks SET priority=? WHERE type=? AND state='pending'`.

**`task create`**

1. Load the type; unknown type is exit 1.
2. Collect inputs (`inputs.py`): `<args>` if non-empty; otherwise the `-a`
   file or stdin. Without `--colsep`, split on `\n` (trailing newline
   tolerated, empty lines dropped) or on `\0` with `--null`, giving one
   argument per record, then chunk by `type.arity`. With `--colsep`, each
   record is one task and `re.split(regex, record)` gives its arguments;
   a record whose column count differs from the arity is an error naming
   the line.
3. A chunking remainder is exit 1 with
   `N inputs do not divide into tasks of M arguments` and no writes. This is
   a deliberate departure from parallel, which would run the last job with
   empty placeholders.
4. `cwd = os.getcwd()`.
5. `--dry-run`: print each task as `<args>` and, below them, the command
   line each invocation would run if the tasks were batched consecutively
   (`hydrate` on successive chunks of `tasks_per_invocation`), then exit 0
   without touching the database. The daemon's real batching depends on
   queue state, and the output says so in a trailing note.
6. One transaction: insert a `submissions` row, then every task with a fresh
   `uuid4`, `state = 'pending'`, the submission id, and the type's current
   priority.
7. `--async`: print the full submission UUID on its own line and exit 0.
   Otherwise hand the submission to `watch.run` (below) and exit with its
   code.

There is no duplicate check. Two identical submissions are two tasks.

**`task watch`** (`watch.py`)

`watch.run(db, selector, out) -> int`, where `selector` is
`Submission(id)` or `Type(name)`. The two differ only in which tasks are
watched and what the total is.

1. Resolve the selector: a submission prefix (8.3, against `submissions`),
   or a type name that must exist.
2. Build the watched set.
   - Submission: every task of the submission. `total` is fixed.
   - Type: every task of the type whose state is `pending` or `in_progress`
     right now. If that set is empty, print `<type>: nothing pending` and
     return 0. On every later pass, add any task of the type that is now
     `pending` or `in_progress` and not yet in the set, so submissions that
     arrive while watching are included and `total` grows.
   Keep a set of task ids already reported.
3. Loop: select the watched tasks in a terminal state (`success`,
   `failure`, `cancelled`) ordered by `finished_at`. For each not yet
   reported, print
   `[<done>/<total>] <short id>  <args>  <state>  [exit=N | signal=NAME]`
   with `done` zero-padded to the width of `total`, and add it to the set.
   If `done == total`, break. Otherwise `time.sleep(1)` and repeat. For a
   type, the width of the counter is recomputed when `total` grows.
4. Print `<succeeded> succeeded, <failed> failed` where cancelled tasks
   count as failed for the summary and the exit code, and return
   `min(failed, 253)`, or 254 when more than 253 failed. This is parallel's
   exit status convention.
5. `KeyboardInterrupt` anywhere in the loop prints, to stderr,
   `detached from <selector>; backlog task watch <reattach> to reattach,
   backlog task cancel <cancel> to stop it`, where `<reattach>` and
   `<cancel>` are `-s <short id>` for a submission and the type name for a
   type, and returns 130.

For a submission, tasks that finished before the watcher attached are printed
in the first pass, so a late watcher sees the whole picture. For a type,
finished history is deliberately not replayed: the type may hold thousands of
old rows, and "watch" means "tell me when the queue is empty". A resubmitted
task leaves the terminal set and will be reported again when it finishes,
with the counter unchanged (`done` counts distinct tasks). Watching is
read-only; any number of watchers may run.

**Decision:** the watcher polls sqlite once a second rather than being
notified by the daemon. A hundred tasks finishing over an hour is a few
thousand cheap indexed reads, and it keeps the daemon ignorant of watchers.

**`task status`**

Query by type or by submission (`--submission=<id>` resolves a prefix
against `submissions`), and optional state, ordered by `rowid` (submission
order) so a listing reads the way the tasks were submitted. Print through `format.table`:
short id, args joined by a space (shell-quoted if they contain whitespace),
state (`pending (solo)` when `solo = 1`), then `exit=N` or `signal=NAME` for
failures only. Exit code 0 even if
the list is empty; exit 1 if the type does not exist.

**`task clear`**

Delete matching rows (by type or submission) that are not `in_progress`.
Print each deleted row as status does. When a submission loses its last
task, delete the submission row. **Decision:** when a task is cleared, every log file for it is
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

By type or submission and state, or by ids. `pending` rows go straight to `cancelled` with
`finished_at`. `in_progress` rows get `cancel_requested = 1` and the command
prints `<id> cancel requested`. **Decision:** `cancel` does not wait for the
daemon to confirm; `status` shows the change on the next pass.

**`task logs`**

Resolve the id and copy the file in its `log` column to stdout. With
`--all`, glob `logs/<id>.*.log`, sort by file mtime, and print each with a
`==> <name> <==` header, so every run of a task is visible. A task that has
never run has no log: print `no log yet` and exit 1.

**`submission list`**

One query: `submissions` left-joined to `tasks`, grouped by submission,
optionally filtered by type (which must exist, else exit 1), ordered by
`created_at DESC`. Print through `format.table`: short id, type,
`created_at` in local time as `YYYY-MM-DD HH:MM`, `<done>/<total>` where
`done` counts terminal states, and `<failed> failed` where failed counts
`failure` and `cancelled`. Exit 0 even when empty. Submissions with no
remaining tasks never appear, because `task clear` deletes them.

### 8.3 Id prefixes

`db.resolve_id(table, prefix)` runs `SELECT id FROM <table> WHERE id LIKE ? || '%'`
against `tasks` or `submissions`; the command decides which, so a task
prefix is never confused with a submission prefix.
Zero rows: `no task matches 'ab12'`. More than one: `'ab12' is ambiguous`
listing the matches. Exact match wins if the prefix equals a full id. Minimum
prefix length is 4 to avoid accidental matches on a single character.

### 8.4 Exit codes of `backlog`

| Code | Meaning |
|------|---------|
| 0    | done |
| 1    | request refused: unknown type or id, running task, chunking remainder |
| 2    | usage error (docopt) |
| 3    | `backlogd` is not running, or its socket is not reachable |
| 0..253, 254 | `task create` (without `--async`) and `task watch`: number of failed tasks, 254 meaning more than 253. parallel's convention. |
| 130  | `task create` or `task watch` detached by `Ctrl-C` |

The two ranges overlap at 1, 2, and 3. A `task create` that fails before
submitting anything exits 1, 2, or 3 and prints why to stderr; one that
submits and then watches exits with the failure count. The stderr text
disambiguates, and scripts that care should use `--async` and `task watch`
separately.

## 9. Output formatting (`format.py`)

One function, `table(rows: list[list[str]]) -> str`, left-aligns columns to
the widest cell with two spaces between. No colour, no unicode box drawing,
so output pipes cleanly into `grep` and `awk`. Short ids are the first eight
characters of the UUID. `progress(done, total)` renders the
`[  7/100]` prefix the watcher uses, zero-padded to the width of `total`.

## 10. Running the daemon, and INSTALL.md

There are no service files. `backlogd` is started in a terminal, as the user,
and lives as long as that terminal (or the `tmux`, `screen` or `nohup` around
it). INSTALL.md has the install, run, verify, upgrade and remove steps.

**Decision: no systemd units or launchd agents until the security story
supports them.** An earlier revision shipped a machine-wide system unit, a
per-user user unit and a launchd plist renderer. The machine-wide one implied
a shared queue, which the single-user policy (8.0) rules out; the per-user
ones were written against that shared-queue model, and a managed service
that outlives the login session raises questions (who may start it, what
environment its tasks inherit, lingering) that we have not answered. They
come back one at a time, each with its own review, when the project needs
them.

## 11. Tests

All tests use `BACKLOG_HOME` pointed at `tmp_path`, so nothing touches the
real data dir.

**`test_constraints.py`**: the adapter only. A good string returns a
one-element list of whatever `parse_device_spec` returned; a bad string
raises `ValueError` with the parser's message and nothing is printed to
stderr. No test asserts anything about the grammar itself.

**`test_script.py`**: the 27-case argument table from 6.2; every rewrite
rule against parallel's documented examples (`dir/a.tar.gz` for `{.}`,
`.bashrc` is not an extension, `{//}` of a bare name is `.`); inferred arity
for each grammar case; `-N` above, equal to, and below the inferred value;
each batching rule in 6.4 as a rejection case with its message; `hydrate`
with arity 2 and `{}` producing a flat pair list; `hydrate` with an embedded
`{/.}` on a single task; `hydrate` with standalone `{/}` on a batch of
three; `fit_batch` with a tiny limit and with an oversized head task.

**`test_inputs.py`**: argv, stdin lines, `--null`, `-a`, `--colsep` with
tab and with a regex, wrong column count names the line, remainder error,
trailing newline tolerated.

**`test_watch.py`**: against a real temporary database with rows inserted
directly. Submission: already-finished tasks printed on first pass; a task
finishing between polls is printed once; counter width; summary line; exit
code 0, 3, and 254; cancelled counts as failed; `KeyboardInterrupt` prints
the detach message with `-s` and returns 130. Type: finished history is not
replayed; a submission inserted between polls grows the total and the
counter width; `nothing pending` exits 0; the detach message names the type.

**`test_db.py`**: schema creation, every row of the transition table (legal
and illegal), identical submissions produce distinct rows, prefix resolution,
the claim query's rowcount check, `type create --replace` cascading priority.

**`test_cli.py`**: drive `cli.main(argv)` with captured stdout against a real
`server.Listener` on a socket in `tmp_path` (the `served` fixture), so every
CLI test crosses the wire and the submitter uid asserted on is the one the
kernel reported; the
pre-split rule for `type create`; the `--` form of `task create`;
`--async` prints exactly one UUID; `--dry-run` writes nothing; chunking
remainder submits nothing; submitting the same glob twice yields twice the
tasks in two submissions; `--submission` and `-s` selection on status, cancel,
clear, resubmit, and watch; `submission list` with and without a type,
newest first, counts, and a cleared submission gone; `cancel` on pending
versus in_progress; `logs` before and after a run; `type create -n 3 -N 2`
rejected.

**`test_machine.py`**: the functional core alone. Each test builds a
`Machine`, a `View` of hand-made `Task` rows, feeds one or more events to
`update`, and asserts on the returned state and commands. No database, no
process, no `reserved`, no fake of any of them. Scenarios: empty queue;
batch assembly up to `max_args` and in fill mode; `Launched` then `Claimed`
moves to the next head; `Refused` waits for a tick, and a child exit clears
it; `SpawnFailed` fails the batch and moves on; missing type and ARG_MAX
produce `FailPending(126)`; exit status 0, 7 and -15 map to success,
failure, and failure-by-signal; a cancelled member is cancelled while its
mates return to pending; a member cleared under us is skipped; an unknown
pid is ignored; an exit that arrives before the claim result is recorded at
the claim; `ClaimFailed` kills the child and moves on, or sends nothing if it
already exited; TERM then KILL after the grace; cancel targets only batches
containing the row; stop with nothing running exits 0; stop terminates,
escalates, and exits when drained; stop is idempotent; `ReservedGone` and
`SentinelExpired` are fatal and exit 1 once drained; a `Launched` after a
stop is claimed then terminated.

**`test_integration.py`**: the shell and everything stateful, against a
real `reserved` (cpu-only config, 256 MiB, started in `tmp_path` with a
relative socket path) and a real `backlogd` subprocess with `--poll 0.1
--kill-grace 0.5 -t`, driven through the real CLI. There is no fake
reservation layer anywhere in the tests: the previous `FakeBackend` was a
snapshot of a subset of `reserved`'s behaviour and would keep passing while
the real integration broke. Scenarios: queue drains and `reserve-status`
shows only the sentinel; a batch shares one log and `resubmit` isolates the
poisoned input with a second log per task; capacity wait (two 128 MiB tasks
run, the third waits, then all succeed); batching by cwd and priority
observed through `-t` output; spawn failures 127 and 126; a cwd removed
before launch fails 126; a type deleted under a pending task fails 126 with
a note; cancel of a running batch records SIGTERM on the member and returns
the mate to pending; a TERM-ignoring child is SIGKILLed after the grace;
cancelling a pending task never runs it; SIGTERM to the daemon kills
children, records failure with signal 15, exits 0 with no `in_progress`
rows and nothing in `reserve-status`; killing `reserved` makes `backlogd`
exit 1 with `reserved restarted`, and the next start's sweep marks a faked
orphan failed with a note in its log; a second daemon on the same database
refuses the lock; `--venv` sets `VIRTUAL_ENV` and `PATH` for the child. The
suite takes about twenty seconds and runs by default; the `slow` marker is
for deselecting it.

**`test_paths.py`**: data-dir and socket discovery order, the private
permission modes, and the schema migration from version 1 (owner columns
arrive as "no owner").

**`test_protocol.py`**: the wire format round trip, `peer_uid` on a
socketpair, the server's dispatch (uid injection, a client that tries to pass
`uid=`, unknown methods, bad lines), the client against a real `Listener`,
and that the real listener's socket is `0600`.

**`test_policy.py`**: the policy's pure functions. `admits` for the daemon's
own uid, another uid, root and the no-owner value; `launch_refusal` for a
batch and type the daemon owns, a foreign or unowned task, a foreign or
unowned type, and a daemon with no uid.

## 12. Milestones

Each milestone is mergeable on its own and ends with its tests green.

1. **Skeleton.** `pyproject.toml`, `docopt-ng` fix in `requirements.txt`,
   `paths.py`, `db.py` with schema and connection, `model.py`,
   `constraints.py`, `format.py`. `backlog type create`, `type list`,
   `type show`, `task create --async` (command-line args only),
   `task status`. Tests: constraints, db, cli basics.
2. **Script engine.** `script.py` complete: grammar, rewrite rules, arity,
   pass two, `hydrate`, `fit_batch`. `type create` validates against
   it. `task create --dry-run`. Tests: script.
3. **Daemon, single task.** `daemon.py` and `runner.py` with one task per
   invocation: lock, sentinel, sweep, loop, reservation, popen, logs, exit
   codes, 126 and 127, reap, shutdown. `task logs`. Tests: `machine.update`
   on synthesized events, first integration tests.
4. **Watching.** `watch.py`, `task watch` by submission and by type,
   synchronous `task create`, `Ctrl-C` detach, exit codes,
   `submission list`. Tests: watch.
5. **Queue management.** `task clear`, `task resubmit`, `task cancel`
   including the in-progress kill path and the batch-mate rule, and
   `--submission` selection everywhere. Tests: cli and daemon cancel
   scenarios.
6. **Batching and venv.** `-n`, `-m`, `-N`, standalone `{}` expansion,
   batch assembly, `--venv`, `env.py`. Tests: batch scenarios, a venv
   integration case that runs a script only present in a temporary venv's
   `bin`.
7. **Input forms and polish.** stdin, `-a`, `--null`, `--colsep`,
   `backlogd -t`, `--version`, service files, README updates for `type list`
   and `type show`, INSTALL notes. Second integration test (reserved
   restart).

Rough size: milestones 1, 2, 4, and 7 are a day each; 3 is the largest at
two to three days because it carries the `reserved` integration and the
process lifecycle; 5 and 6 are a day or two each.

## 13. Open questions

Decisions above are made; these need your call before or during the
relevant milestone.

1. **Priority on tasks or only on types?** The schema copies priority from
   the type. If you later want `task create --priority`, the column is
   already there and only the CLI changes. Leaving it out of v1.
2. **The sentinel reservation** (7.6) assumes `reserved` accepts a
   constraint with no RAM or compute. **Confirmed** against reserved 0.1.0:
   `Reservation("backlogd", DeviceConstraint())` is granted as a zero-size
   allocation on whatever device exists and `check()` works on it. It must
   not name a type: a GPU-only `reserved` has no `cpu` device. The fallback (keeping a
   copy of each task lease) is no longer needed.
3. **Log retention.** `task clear` deletes logs (8.2). If logs should
   outlive their rows, drop that rule and add a `backlog logs prune` later.
4. **Context replace (`-X`).** parallel's `-X` repeats an argument that
   contains a placeholder once per input, so a batched pairs worker could
   take `--in {1} --out {2}` per item instead of a flat list. The batching
   rules in 6.4 forbid `{N}` under batching precisely because `-X` is not
   there yet. Add it if a real worker needs it; the grammar does not change.
5. **Watcher exit code overlap** (8.4). `task create` exits 1 both for "one
   task failed" and for "refused before submitting". If that bites, give the
   pre-submit errors a code above 254.
6. **`attempt` in parsemonad or in backlog?** Section 6.2 needs Parsec's
   `try`. It is five lines in `script.py` today. If `parsemonad` grows an
   `attempt` combinator, delete ours and import it; the grammar does not
   change.
