# Backlog

Backlog is a small set of command line tools for job management. You define
*types* of work along with the hardware each one needs, then submit *tasks* of
those types. `backlogd` runs as many tasks in parallel as your hardware allows.

Backlog is the queue in front of [reserved](https://github.com/andrewguy9/reserved).
`reserved` grants or rejects a hardware reservation immediately and never
queues. Backlog holds the tasks that do not fit yet and starts them as capacity
frees up, so the hardware stays busy.

If you know `xargs`, backlog should feel familiar: a type is the utility and
its fixed arguments, tasks are the input, and `backlogd` is the part that
builds command lines and runs them. The differences are that the input is
durable, the work survives your terminal, and parallelism comes from hardware
reservations rather than `-P`.

| `xargs`          | backlog                                  | Where                        |
|------------------|------------------------------------------|------------------------------|
| `-I replstr`     | `@1`..`@9` in the script                 | `type create -- <script>`    |
| `-J replstr`     | `@@` in the script                       | `type create -- <script>`    |
| `-n number`      | `-n <max-args>`                          | `type create`                |
| `-s size`        | automatic, from `ARG_MAX`                | `backlogd`                   |
| `-0`             | `--null`                                 | `task create`                |
| `-L number`      | `--arity=<k>`, arguments per task        | `type create`                |
| `-t`             | `-t`, and the first line of every log    | `backlogd`                   |
| `-P maxprocs`    | hardware reservations from `reserved`    | `backlogd`                   |
| exit 126 / 127   | recorded as the task's exit code         | `task status`                |

The [command reference](#command-reference) below explains each option.

## Example

Say I have a hundred audio files I want to transcribe:

```bash
ls audio

1.wav 2.wav 3.wav ...
```

We can transcribe one file with a command like:

```
whisper 1.wav --output_format txt
```

We could loop over the files, but then we get no parallelism. To use backlog,
first create a type. A type needs a name, the resources required to run one
task of that type, and the script that runs it.

```
backlog type create transcribe type=cuda,ram=10000,compute=20 -- whisper @1 --output_format txt
```

The type name is `transcribe`. The requirements are written in the
[reserved](https://github.com/andrewguy9/reserved) constraint DSL. The script
is the series of command line arguments after `--`. The script is stored as an
argument list and executed directly, without a shell.

`backlog type create` has a few optional parameters:

```
backlog type create [--replace] [--priority=<priority>] [-n <max-args>] [--arity=<k>] [--venv=<dir>] <name> <requirements> -- <script>
```

`-n`, `--arity`, and `--venv` are described below.

Now we can submit tasks:

```bash
backlog task create [--null] <type> [<args...>]
```

For our example:

```bash
backlog task create transcribe audio/*.wav
```

To check on progress:

```bash
backlog task status [--success|--failure|--pending|--in-progress|--cancelled] <type>
```

In our example:

```bash
backlog task status transcribe
3f9a1c2e  audio/1.wav    success
8b07d4f1  audio/2.wav    failure      exit=1
c1e55a90  audio/3.wav    in_progress
d72b8e03  audio/4.wav    in_progress
e4a0f61b  audio/5.wav    pending
...
97c3d2aa  audio/100.wav  pending
```

Each task has a UUID. Commands that take a task accept any unique prefix of
it, and status prints the first eight characters. The sqlite row id is an
implementation detail and never appears in the interface.

You can remove tasks from the database with `backlog task clear`:

```bash
backlog task clear [--success|--failure|--pending|--cancelled] <type>
```

Some time later, once everything has finished, we can clear the succeeded
tasks and resubmit the failed one:

```bash
backlog task clear --success transcribe
3f9a1c2e  audio/1.wav
c1e55a90  audio/3.wav
d72b8e03  audio/4.wav
...
97c3d2aa  audio/100.wav

backlog task status transcribe
8b07d4f1  audio/2.wav    failure      exit=1

backlog task resubmit --failure transcribe
8b07d4f1  audio/2.wav    pending
```

Pending or running tasks can be cancelled:

```bash
backlog task cancel <id>...
backlog task cancel [--pending|--in-progress] <type>
```

## Scripts and placeholders

A script is a command and its arguments, with placeholders that `backlogd`
fills from task arguments. The two placeholder forms mirror `xargs -I` and
`xargs -J`.

**`@1`..`@9`** are replaced by the task's positional arguments, like `-I`.
Like `-I`, replacement happens inside an argument, not only when the
placeholder is the whole argument, so a script can derive related paths:

```
backlog type create transcribe type=cuda,ram=10000 -- whisper @1 --output_dir @1.out
```

**`@@`** is replaced by every argument of every task in the batch, inserted as
separate arguments at that position, like `-J`:

```
backlog type create -n 8 transcribe type=cuda,ram=10000 -- whisper @@ --output_format txt
```

A type's *arity* is the number of arguments one task has. It decides how
`backlog task create` splits input into tasks. By default it is the highest
`@N` the script uses, or one if the script only uses `@@`. `--arity=<k>` sets
it explicitly, which is how a script that only uses `@@` says its arguments
come in pairs or triples; see [the pairs example](#example-input-and-output-pairs).
`--arity` must be at least the highest `@N` used, and `@@` cannot be combined
with `@2` or above.

## Submitting tasks

`backlog task create` takes its input the way `xargs` does, then chunks it
into tasks by the type's arity, the way `xargs -n` chunks arguments into
command lines. Arguments given on the command line are used as-is, already
split by the shell. With no arguments, input is read from stdin, one argument
per line. `--null` reads NUL-separated input instead, like `xargs -0`, for
use with `find -print0`:

```bash
find audio -name '*.wav' -print0 | backlog task create --null transcribe
```

For a type with arity two, such as `convert @1 @2`, every pair of inputs
becomes one task. Leftover input that does not fill a task is an error, and
nothing is submitted.

### Example: input and output pairs

Say `upscale.py` takes source and destination paths in pairs, and like a
good batch tool it loads its model once and exits non-zero if any pair
failed:

```
Usage: upscale.py (<src_path> <dst_path>)...
```

One task is one pair, and a batch hands the worker several pairs in a row.
That is `--arity=2` with `@@`:

```bash
backlog type create upscale type=cuda,ram=8000 --arity=2 -n 10 --venv ~/envs/upscale -- python upscale.py @@
```

`--arity=2` tells `task create` to take arguments two at a time, and `@@`
lays the batch out flat, so ten tasks become
`python upscale.py src1 dst1 src2 dst2 ... src10 dst10`. Submit pairs on the
command line:

```bash
backlog task create upscale in/a.png out/a.png in/b.png out/b.png
```

or generate them. Each argument is one NUL-terminated field, so a pair is
two fields:

```bash
for f in in/*.png; do printf '%s\0%s\0' "$f" "out/${f##*/}"; done \
  | backlog task create --null upscale
```

An odd number of fields is an error and nothing is submitted. Status shows
each task's pair:

```
backlog task status upscale
5c1d0a7e  in/a.png out/a.png    success
9e4f22b0  in/b.png out/b.png    pending
```

Without batching, the same worker is just `python upscale.py @1 @2`; the
arity of two is then inferred from `@2` and `--arity` is not needed.

## Task identity

A task is identified only by its UUID. Backlog does not try to decide whether
two submissions are "the same work": submitting `transcribe audio/1.wav`
twice creates two tasks, and both run. Deduplicating would need a notion of
identity that is wrong somewhere (is `a.wav` from two directories one file or
two?), so the tool stays out of it. If you submitted something by mistake,
`backlog task status` shows it and `backlog task cancel` or
`backlog task clear` removes it.

Type names are unique. `backlog type create` with an existing name is
rejected unless `--replace` is given. Replacing a type updates its
requirements, script, batch size, and virtual environment; pending tasks of
that type run with the new definition.

## Batching

Many workers are much faster when handed several inputs at once, because they
load a model once and reuse it. `-n <max-args>` on a type tells `backlogd` to
run up to that many tasks in a single process, exactly as `xargs -n` limits
arguments per command line. The script uses `@@` for the combined arguments:

```
backlog type create -n 8 transcribe type=cuda,ram=10000,compute=20 -- whisper @@ --output_format txt
```

With a hundred pending tasks this runs `whisper audio/1.wav ... audio/8.wav
--output_format txt`, then the next eight, and so on. A batch is formed from
the head of the queue: the highest priority pending task, followed by pending
tasks of the same type and working directory in submission order, up to `n`.
As with `xargs -s`, a batch also stops before the command line would exceed
the system's `ARG_MAX`; backlog applies that limit automatically.

Each task keeps its own identity and row. The tasks in a batch share one
reservation, one process, one log, and one exit code, so they succeed or fail
together. The default is `-n 1`.

**Batching only works if the worker honours Unix exit codes.** Backlog
cannot see inside the process; the exit code is the only signal it has. A
worker that is handed ten files must exit non-zero if any of them failed,
otherwise the bad file is recorded as a success and nobody finds out. One
poisonous file marks all ten tasks failed. That is the right outcome, and
the retry path makes it cheap: `backlog task resubmit` runs resubmitted
tasks one at a time, so the next pass isolates the bad file and the nine good
ones succeed on their own. Pass `--batch` to resubmit if the whole batch
failed for an unrelated reason, such as a driver crash, and you want them
batched again.

The `whisper` command line tool does not follow this rule. It catches a
per-file error, prints `Skipping <file> due to ...`, carries on, and exits
0. To batch it safely, wrap it in a script that checks each expected output
exists and exits 1 if any is missing. For tools you cannot fix, use `-n 1`
and accept the model reload per file.

## Working directory

Tasks are submitted from some working directory, and `backlogd` runs from a
different one. `backlog task create` records the submitter's current directory,
and `backlogd` starts the task's process in that directory, so relative paths
in the arguments and in the script's output behave exactly as they would if
you ran the command by hand.

## Virtual environment

Different types often need different dependency sets. `--venv=<dir>` on a type
names a directory containing `bin/python`, such as a venv, uv, or conda
environment. The path is made absolute when the type is created.

`backlogd` prepares the child's environment the same way the `reserved` SDK's
`popen_python()` does for a Python worker: it sets `VIRTUAL_ENV`, puts
`<dir>/bin` at the front of `PATH`, and drops `PYTHONPATH` and `PYTHONHOME`.
It then launches the script with `Reservation.popen()` rather than
`popen_python()`, because a backlog script is an arbitrary command rather than
a Python module. With the venv on `PATH`, `whisper` resolves to the copy
installed in that environment and `python` to that environment's interpreter.
Nothing sources an `activate` script and no shell is involved. Without
`--venv`, the child inherits the daemon's environment.

## Exit codes and logs

Every finished task records how its process ended. Exit code 0 is `success`;
anything else is `failure`. Status shows the exit code only for failures,
since success implies zero. This is the whole contract between backlog and
a worker: exit 0 means every input was handled, anything else means at least
one was not. Workers that swallow errors and exit 0 defeat the tool. Backlog follows the `xargs` conventions for the
cases where the command never really ran: a command that cannot be executed
records exit 126, one that cannot be found records 127, and a process killed
by a signal is shown as `signal=TERM` rather than an exit code.

`backlogd` captures each task's stdout and stderr to a per-task log file under
the backlog data directory. The first line of every log is the exact command
line that was run, as `xargs -t` would print it, so a failure can be
reproduced by hand. `backlog task logs <id>` prints the log. Tasks in a batch
share one log file.

## Command reference

### `backlog type create`

```
backlog type create [--replace] [--priority=<priority>] [-n <max-args>] [--arity=<k>] [--venv=<dir>] <name> <requirements> -- <script>
```

| Option / argument         | Meaning |
|---------------------------|---------|
| `<name>`                  | Name of the type. Tasks refer to it. |
| `<requirements>`          | Hardware one invocation needs, in the `reserved` constraint DSL, for example `type=cuda,ram=10000,compute=20`. |
| `-- <script>`             | The command and arguments to run. Everything after `--` is kept verbatim as an argument list. `@1`..`@9` and `@@` are placeholders, see [Scripts and placeholders](#scripts-and-placeholders). |
| `--replace`               | Overwrite an existing type of the same name. Without it, a duplicate name is an error. Pending tasks pick up the new definition. |
| `--priority=<priority>`   | Integer, higher runs first. Default 0. Ties run in submission order. |
| `-n <max-args>`           | Maximum tasks per invocation, like `xargs -n`. Default 1. Only useful with `@@`. See [Batching](#batching). |
| `--arity=<k>`             | Arguments per task. Default: the highest `@N` in the script, or 1. Needed when a script uses only `@@` but takes its arguments in groups. See [Scripts and placeholders](#scripts-and-placeholders). |
| `--venv=<dir>`            | Directory with `bin/python` to put on the child's `PATH`. See [Virtual environment](#virtual-environment). |

### `backlog task create`

```
backlog task create [--null] <type> [--] [<args...>]
```

| Option / argument | Meaning |
|-------------------|---------|
| `<type>`          | The type to run. |
| `<args...>`       | Task arguments. Chunked into tasks by the type's arity. If omitted, arguments are read from stdin, one per line. |
| `--null`          | Read stdin as NUL-separated arguments, like `xargs -0`. For `find -print0`. |
| `--`              | Ends option parsing, so arguments that start with `-` can follow. |

The submitter's current directory is recorded with every task.

### `backlog task status`

```
backlog task status [--success|--failure|--pending|--in-progress|--cancelled] <type>
```

Lists tasks of `<type>` with their short id, arguments, state, and for
failures the exit code or signal. The state flags filter to one state.

### `backlog task clear`

```
backlog task clear [--success|--failure|--pending|--cancelled] <type>
```

Deletes tasks of `<type>` from the database and prints what was deleted. With
no state flag, every task that is not `in_progress` is deleted. Running tasks
are never cleared; cancel them first.

### `backlog task resubmit`

```
backlog task resubmit [--failure|--cancelled] [--batch] <type>
backlog task resubmit [--batch] <id>...
```

Moves finished tasks back to `pending`, keeping their ids. With no state flag,
both failed and cancelled tasks are resubmitted.

Resubmitted tasks run one at a time, even if their type has `-n` greater
than one, so a failed batch is pulled apart and the task that caused the
failure is isolated. `--batch` resubmits them as ordinary tasks that may be
batched again. Status shows a task that will run alone as `pending (solo)`.

### `backlog task cancel`

```
backlog task cancel <id>...
backlog task cancel [--pending|--in-progress] <type>
```

Cancels tasks by id, or every task of `<type>` in the given state. Pending
tasks are cancelled immediately. Running tasks are killed by `backlogd` on its
next pass. See [Cancellation](#cancellation).

### `backlog task logs`

```
backlog task logs <id>
```

Prints the task's log: the command line that ran, then its stdout and stderr.

### `backlogd`

```
backlogd [-t] [--db=<path>] [--poll=<seconds>]
```

| Option            | Meaning |
|-------------------|---------|
| `-t`              | Echo each command line to stderr as it starts, like `xargs -t`. |
| `--db=<path>`     | Path to the sqlite database. Defaults to the backlog data directory. The CLI uses the same default. |
| `--poll=<seconds>`| How often to retry a refused reservation and check for new tasks. |

Task ids are UUIDs. Anywhere an `<id>` is accepted, any unique prefix works.

## Daemon

`backlogd` can be run as a launchd service on macOS, a systemd service on
Linux, or directly from the command line. `backlogd -t` additionally echoes
each command line to stderr as it starts, like `xargs -t`.

Tasks are recorded in a local sqlite file and move through a state machine:

```
pending
  |-> in_progress
  |     |-> success
  |     |-> failure   --> pending   (backlog task resubmit)
  |     |-> cancelled --> pending   (backlog task resubmit)
  |-> cancelled       --> pending   (backlog task resubmit)
```

### Scheduling

Scheduling is strict priority. `backlogd` always looks at the highest priority
pending task (ties broken by submission order) and tries to reserve hardware
for it. If the reservation is refused, it waits and tries that same task again.
It does not look past the head of the queue for a smaller task that would fit.
This is simple and predictable, at the cost of some idle hardware while a large
task waits. A task whose requirements can never be satisfied blocks the queue.

### Cancellation

Only the daemon touches child processes, so the CLI never signals them
directly. `backlog task cancel` moves a pending task straight to `cancelled`.
For a task that is `in_progress` it sets a cancel flag on the row, and
`backlogd` kills that process group on its next pass. When the process is
reaped the flagged task becomes `cancelled`. Other tasks that shared the batch
return to `pending` so they run again.

### Collision prevention

`backlogd` acquires a reservation from `reserved` through the Python SDK and
forks the task's process with `Reservation.popen()`, so the child inherits the
lease and the device visibility environment (for example `CUDA_VISIBLE_DEVICES`).
`backlogd` holds its own copy of the lease until it has reaped the child and
recorded the exit code.

If `reserved` restarts, every lease is lost and backlog can no longer promise
collision avoidance. `backlogd` treats this as fatal: it kills its children and
exits non-zero. The service manager can restart it, and the startup sweep below
marks the interrupted tasks as failed.

### Single daemon

Only one `backlogd` may be attached to a database at a time, and a process may
only run tasks while it holds that attachment. `backlogd` takes an exclusive
`flock` on a lock file next to the database at startup and exits if another
daemon already holds it.

### Crash recovery

If `backlogd` dies, its sqlite state still shows tasks as `in_progress`. We
cannot reliably reattach to those processes, so on startup `backlogd` marks
every `in_progress` task as `failure` with no exit code. A task that wrote its
output and then had its daemon die is still counted as failed; resubmit it if
you know it is fine.

Children are started in their own process group so that an orderly shutdown
can kill them. On Linux, `backlogd` additionally sets `PR_SET_PDEATHSIG` on
each child so the kernel kills it if the daemon dies unexpectedly. There is no
portable equivalent, so on macOS a crashed daemon can leave orphans running.

### Pseudocode

```
lock   = flock(db_path + ".lock", exclusive)   # exit if already held
db     = open(db_path)

# startup sweep
for task in db.tasks(state=in_progress):
    task.state = failure
    task.exit_code = None

running = []                                   # (batch_tasks, child, reservation)

loop forever:
    # honour cancel requests
    for tasks, child, _ in running:
        if any(t.cancel_requested for t in tasks):
            killpg(child.pid, SIGTERM)

    # reap finished children
    for tasks, child, reservation in running:
        if child.poll() is not None:
            for t in tasks:
                t.exit_code = child.returncode  # negative means signal
                if t.cancel_requested:        t.state = cancelled
                elif any cancel in tasks:     t.state = pending   # batch-mate was cancelled
                elif child.returncode == 0:   t.state = success
                else:                         t.state = failure
            reservation.release()
            running.remove(...)

    # strict priority: only ever consider the head of the queue
    head = db.first_pending(order_by=[priority desc, submitted asc])
    if head is None:
        sleep(poll_interval)
        continue

    type  = db.type(head.type)
    batch = [head] + db.next_pending(type=head.type, cwd=head.cwd,
                                     limit=type.max_args - 1)
    batch = trim_to_arg_max(type.script, batch)  # like xargs -s

    try:
        reservation = sdk.Reservation(
            "backlog:" + head.id,
            constraints(type.requirements)).acquire()
    except ReservationUnavailable:
        sleep(poll_interval)                   # head does not fit yet; wait
        continue
    except ReservationExpiredError, ConnectionError:
        for _, child, _ in running: killpg(child.pid, SIGKILL)
        exit(1)                                # reserved went away

    argv = substitute(type.script,
                      positional=head.args,                    # @1..@9, within args
                      all=[a for t in batch for a in t.args])  # @@, as separate args
    env  = venv_env(type.venv) if type.venv else os.environ
    log  = open(log_path(head.id), "w")
    log.write(shell_quote(argv) + "\n")        # like xargs -t
    if trace: stderr.write(shell_quote(argv) + "\n")
    try:
        child = reservation.popen(argv, cwd=head.cwd, env=env,
                                  stdout=log, stderr=log,
                                  start_new_session=True,
                                  preexec_fn=set_pdeathsig_if_linux)
    except FileNotFoundError:  mark(batch, failure, exit_code=127); continue
    except PermissionError:    mark(batch, failure, exit_code=126); continue
    for t in batch:
        t.state = in_progress
        t.pid   = child.pid
    running.append((batch, child, reservation))
```

Timeouts and automatic retries are deliberately left out of the first version.
