# Backlog

Backlog is a small set of command line tools for job management. You define
*types* of work along with the hardware each one needs, then submit *tasks* of
those types. `backlogd` runs as many tasks in parallel as your hardware allows.

Backlog is the queue in front of [reserved](https://github.com/andrewguy9/reserved).
`reserved` grants or rejects a hardware reservation immediately and never
queues. Backlog holds the tasks that do not fit yet and starts them as capacity
frees up, so the hardware stays busy.

If you know [GNU parallel](https://www.gnu.org/software/parallel/), backlog
should feel familiar. It borrows parallel's argument conventions and their
meanings: `{}` and `{1}` placeholders with the `{.}` `{/}` `{//}` `{/.}`
modifiers, `-N` for arguments per task, `-n` and `-m` for arguments per
command line, `--colsep`, `--null`, `-a`, `--dry-run`, and `-t`. Where
parallel's mechanics do not apply, the equivalent lives elsewhere: `-j`,
`--memfree`, and `--load` become hardware reservations in `reserved`, and
`--joblog` and `--retry-failed` become a sqlite database and
`backlog task resubmit`. Where the two differ, this README says so.

| GNU parallel                       | backlog                                        | Where            |
|------------------------------------|------------------------------------------------|------------------|
| `{}` `{.}` `{/}` `{//}` `{/.}`     | same                                           | type script      |
| `{1}` `{2}` `{1.}` `{2/}` ...      | same                                           | type script      |
| `-N <k>`                           | `-N <k>`, arguments per task                   | `type create`    |
| `-n <k>`, `--max-args`             | `-n <k>`, arguments per command line           | `type create`    |
| `-m`                               | `-m`, as many as fit in `ARG_MAX`              | `type create`    |
| `--null`, `-0`                     | `--null`                                       | `task create`    |
| `-a <file>`, `--arg-file`          | `-a <file>`                                    | `task create`    |
| `--colsep <regex>`                 | `--colsep <regex>`                             | `task create`    |
| `--dry-run`                        | `--dry-run`                                    | `task create`    |
| `--wd .`                           | always: the submitter's cwd is recorded        | `task create`    |
| `-t`, `--verbose`                  | `-t`, and the first line of every log          | `backlogd`       |
| blocks until jobs finish           | same by default; `--async` returns a handle    | `task create`    |
| exit status = failed jobs          | same                                           | `task create`, `task watch` |
| `--retry-failed`, `--resume-failed`| `task resubmit --failure`                      | `task resubmit`  |
| `-j`, `--memfree`, `--load`        | hardware reservations                          | `reserved`       |
| `--joblog`, `--results`            | sqlite database and per-run log files          | `backlogd`       |
| `--retries`, `--timeout`, `--halt` | not in version one                             |                  |

The [command reference](#command-reference) explains each option.

## Terminal overview

`backlog top` shows live device reservations, running batches, queue depths,
oldest wait times and recent task outcomes. It refreshes once a second.
Select a reservation to highlight its share of each device's resources; press `w` to cycle the 15-minute, 1-hour and 24-hour windows.

The **Up next** table lists pending task inputs in priority/FIFO order,
with their priority, wait time and submission. The **Progress** table shows
done/total tasks, a percentage and a progress bar per recipe, beside the
inputs of the tasks now running under it. Press `g` to switch to individual
submissions, or start with `--group submissions`; each submission row previews
its task inputs, running first, then pending, then finished, so alike
submissions can be told apart. Previews end in `...` when clipped; Enter shows
the whole preview. The bar widens with the terminal.
Tab cycles progress, up next and active reservations; arrows select and
Enter opens details. Larger terminals show more rows; all three tables fit
at 80×24 with four devices.
The focused table has a filled heading and its current row is yellow with
a `>` cursor. Other tables remember their selections with dim `.` markers.
Active reservations identify their running work as `recipe: task inputs`,
including the inputs of every task in a batch, up to the preview limit.
Long labels end in `...`; Enter shows the preview and full command.

Progress counts retained task rows: successful, failed and cancelled tasks
are done. Resubmitting reopens a task, and clearing removes it from the
progress denominator. Recent outcome rates still count completed attempts,
including earlier failures on retries. The queue preview includes the first
100 pending tasks; submission progress includes up to 100 submissions, with
active work first. Preview limits are labelled; recipe and queue totals
include all tasks. Pending tasks may be combined into one invocation by
batching, so the queue is an ordered task list rather than a run forecast.

```sh
backlog top
backlog top --socket /run/backlog/backlogd.sock
backlog top --format text
backlog top --group submissions
```

After installing this update, restart `backlogd` with your usual service or
launch command before opening the live screen. The daemon automatically
migrates its database to schema 3; older daemon versions cannot open that
schema. Outcome history starts at the migration and survives retries,
clearing tasks and daemon restarts. Existing pending tasks have unknown wait
times until they are requeued. Percentages exclude cancellations; Tasks/Min
counts successful and failed task attempts over the actual recorded window.

The device grid reports reserved capacity. Measured resource use is deferred.
Its columns are the resource names from the `reserved` config: every device
has `ram` in MiB, a GPU also has `sms` (streaming multiprocessors) and the CPU
has `threads`. A device without a column's resource shows `n/a`. Requirements
use the same names, so `type=cuda,sms=20` and `type=cpu,threads=4` both work.
Reservation sampling happens outside scheduling; stale reservation data is
labelled with its own age. A daemon disconnect keeps the last screen visible
while reconnecting. An unavailable daemon on startup exits with status 3;
`--timeout` controls the snapshot deadline (default 0.75 seconds).

For reproducible testing, an explicit mock snapshot or replay uses the same
renderer and update loop without contacting the daemon:

```sh
backlog top --mock tests/fixtures/tui/replay.json --select rsv-a1 --loop
```

For a single off-screen frame, add `--format text`
or `--format svg`. Run `backlog top --help` for the options. From a source
checkout, `python3 -m backlog top ...` invokes the same CLI without needing
to reinstall the console script. See [TUI_PLAN.md](TUI_PLAN.md) for the
implementation outline and mock fixtures.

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
invocation of it, and the script that runs it.

```
backlog type create transcribe type=cuda,ram=10000,sms=20 -- whisper {} --output_format txt
```

The type name is `transcribe`. The requirements are written in the
[reserved](https://github.com/andrewguy9/reserved) constraint DSL. The script
is the series of command line arguments after `--`, with `{}` standing for
the task's argument exactly as in parallel. The script is stored as an
argument list and executed directly, without a shell.

Now we can submit tasks:

```bash
backlog task create transcribe audio/*.wav
```

Like parallel, this blocks and reports each task as it finishes:

```
[  1/100] 3f9a1c2e  audio/1.wav    success
[  2/100] c1e55a90  audio/3.wav    success
[  3/100] 8b07d4f1  audio/2.wav    failure  exit=1
...
[100/100] 97c3d2aa  audio/100.wav  success
99 succeeded, 1 failed
```

and exits with the number of failed tasks. Press `Ctrl-C` to stop watching;
the tasks keep running in the background, and the command prints the handle
to reattach with. To skip watching altogether, pass `--async`:

```bash
backlog task create --async transcribe audio/*.wav
7d3e9b1a-4c2f-4a8e-9f10-2b6c8d0e1f23
```

That handle is a *submission*: the group of tasks one `task create` made.
Reattach to it from any terminal with `backlog task watch -s 7d3e`, watch
everything queued for the type with `backlog task watch transcribe`, or look
without waiting:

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

Each task and each submission has a UUID. Commands that take one accept any
unique prefix, and listings print the first eight characters. The sqlite row
id is an implementation detail and never appears in the interface.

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
fills from task arguments. The placeholders are GNU parallel's, with
parallel's meanings.

| Placeholder | Expands to |
|-------------|------------|
| `{}`        | the argument, or every argument of the invocation when batching |
| `{.}`       | without its extension: `dir/a.wav` becomes `dir/a` |
| `{/}`       | basename: `a.wav` |
| `{//}`      | dirname: `dir`, or `.` when there is none |
| `{/.}`      | basename without extension: `a` |
| `{1}` `{2}` ... | the task's first, second, ... argument |
| `{1.}` `{2/}` `{1//}` `{2/.}` | positional with a modifier |

So a type can derive related paths from its input:

```
backlog type create transcribe type=cuda,ram=10000 -- whisper {} --output_dir out/{/.}
```

A placeholder may sit inside a longer argument, as above, as long as the
invocation handles one task. When a type batches (`-n` above the arity, or
`-m`), `{}` expands to several arguments, so it must be an argument of its
own, and `{1}`-style positionals are not allowed because there is no single
task to refer to. Modifiers still apply to each expanded argument, so
`whisper {.}` on a batch of three strips three extensions.

### Arity

A type's *arity* is the number of arguments one task has. It decides how
`backlog task create` splits input into tasks. By default it is the highest
`{N}` the script uses, or one. `-N <k>` sets it explicitly, exactly as
parallel's `-N` does, and is how a script that only uses `{}` says its
arguments come in pairs; see [the pairs example](#example-input-and-output-pairs).
`-N` must be at least the highest `{N}` used.

## Submitting tasks

`backlog task create` takes its input the way parallel does and chunks it into
tasks by the type's arity. Arguments on the command line are used as-is,
already split by the shell. With no arguments, input comes from stdin, one
argument per line, or from a file with `-a`. `--null` reads NUL-separated
input instead, for use with `find -print0`:

```bash
find audio -name '*.wav' -print0 | backlog task create --null transcribe
```

With `--colsep <regex>`, each line is one task and the regex splits it into
that task's arguments, as in parallel. The number of columns must equal the
arity.

For a type with arity two, every pair of inputs becomes one task. Leftover
input that does not fill a task is an error and nothing is submitted. This
is one place backlog departs from parallel, which would run the last job with
empty placeholders: a stream cannot know its length, but a submission can, so
refusing is safer than launching a worker with half a pair.

`--dry-run` prints the tasks that would be created and the command line each
invocation would run, writes nothing, and exits 0.

### Watching, detaching, and reattaching

Every `task create` makes a *submission*, a group with its own UUID holding
exactly the tasks that command created. There are three ways to use it:

- **Watch synchronously.** The default. `task create` prints each task as it
  finishes, with a progress counter, then a summary, and exits with the
  number of failed tasks, like parallel.
- **Fire and forget.** `task create --async` prints the submission id and
  exits 0 immediately.
- **Check later.** `backlog task watch -s <submission>` attaches to a
  submission from any terminal and behaves exactly as the synchronous
  `task create` would have, including the exit code. Any number of watchers
  can attach at once; they only read.

A watcher can also follow a whole type: `backlog task watch transcribe`
reports every task of the type that is pending or running when it attaches,
and any submitted while it watches, until the type's queue is empty. The
total in the progress counter grows as work arrives. Use it when several
submissions are in flight and you want to know when the machine is done.

Lost a submission id? `backlog submission list [<type>]` prints every
submission, newest first, with its type, submitter, creation time and progress.

`Ctrl-C` in a watcher detaches. It never cancels work, because the daemon
owns the processes and the watcher is only a reader. The watcher prints the
submission id and the `task cancel --submission` command to use if stopping
the work was the intent. This is the other place backlog differs from
parallel, where `Ctrl-C` kills the jobs.

`--submission=<id>`, or `-s <id>` for short, is accepted wherever `<type>`
selects tasks, so `task watch`, `task status`, `task cancel`, `task clear`,
and `task resubmit` can all work on one submission or on a whole type.

### Example: input and output pairs

Say `upscale.py` takes source and destination paths in pairs, and like a
good batch tool it loads its model once and exits non-zero if any pair
failed:

```
Usage: upscale.py (<src_path> <dst_path>)...
```

One task is one pair, and a batch hands the worker several pairs in a row.
That is `-N 2` for the arity and `-n 20` for ten pairs per command line:

```bash
backlog type create upscale type=cuda,ram=8000 -N 2 -n 20 --venv ~/envs/upscale -- python upscale.py {}
```

`-N 2` tells `task create` to take arguments two at a time, and `{}` lays
the batch out flat, so ten tasks become
`python upscale.py src1 dst1 src2 dst2 ... src10 dst10`. Submit pairs on the
command line:

```bash
backlog task create upscale in/a.png out/a.png in/b.png out/b.png
```

or one pair per line with `--colsep`:

```bash
paste <(ls in/*.png) <(ls in/*.png | sed 's#^in/#out/#') \
  | backlog task create --colsep '\t' upscale
```

An odd number of arguments, or a line with the wrong number of columns, is
an error and nothing is submitted. Status shows each task's pair:

```
backlog task status upscale
5c1d0a7e  in/a.png out/a.png    success
9e4f22b0  in/b.png out/b.png    pending
```

Without batching, the same worker is `python upscale.py {1} {2}`; the arity
of two is then inferred from `{2}` and `-N` is not needed.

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
requirements, script, batching, and virtual environment; pending tasks of
that type run with the new definition.

## Batching

Many workers are much faster when handed several inputs at once, because they
load a model once and reuse it. `-n <k>` on a type sets the maximum number of
arguments per command line, with parallel's and xargs's meaning, so the
number of tasks per invocation is `k` divided by the arity. `-m` instead
packs as many tasks as fit under the system's `ARG_MAX`. The default is one
task per invocation. The script uses `{}` for the combined arguments:

```
backlog type create -n 8 transcribe type=cuda,ram=10000,sms=20 -- whisper {} --output_format txt
```

With a hundred pending tasks this runs `whisper audio/1.wav ... audio/8.wav
--output_format txt`, then the next eight, and so on. A batch is formed from
the head of the queue: the highest priority pending task, followed by pending
tasks of the same type, working directory, and priority in submission order,
up to the limit. A batch always stops before the command line would exceed
`ARG_MAX`, whichever flag set the size.

Each task keeps its own identity and row. The tasks in a batch share one
reservation, one process, one log, and one exit code, so they succeed or fail
together.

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
exists and exits 1 if any is missing. For tools you cannot fix, leave the
type unbatched and accept the model reload per file.

## Working directory

Tasks are submitted from some working directory, and `backlogd` runs from a
different one. `backlog task create` records the submitter's current directory,
and `backlogd` starts the task's process in that directory, so relative paths
in the arguments and in the script's output behave exactly as they would if
you ran the command by hand. This is parallel's `--wd .`, always on.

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
one was not. Workers that swallow errors and exit 0 defeat the tool.

For the cases where the command never really ran, backlog follows the xargs
and parallel conventions: a command that cannot be executed records exit
126, one that cannot be found records 127, and a process killed by a signal
is shown as `signal=TERM` rather than an exit code.

`task create` and `task watch` exit like parallel: 0 when every task
succeeded, otherwise the number of failed tasks, capped at 253, with 254
meaning more than that.

`backlogd` captures each run's stdout and stderr to a log file under the
backlog data directory, named by the task and the process id, so a task that
is retried gets a fresh file per run. The first line of every log is the
exact command line that was run, as `parallel -t` would print it, so a
failure can be reproduced by hand. `backlog task logs <id>` prints the latest
run's log and `--all` prints every run. Tasks in a batch share one log file.

## Installation

backlog is a Python package with three dependencies: `docopt-ng`, `reserved`
and `parsemonad`. Install `backlogd` so that everyone who shares the hardware
submits to the same queue: priority is only scheduled across the tasks one
daemon can see. [INSTALL.md](INSTALL.md) has the recipes, a machine-wide
systemd service for shared boxes and a per-user systemd service or launchd
agent for single-user ones, each with verification, upgrade and removal
steps. The short, per-user version:

```bash
python3 -m venv ~/.local/share/backlog/venv
~/.local/share/backlog/venv/bin/python -m pip install .
export PATH="$HOME/.local/share/backlog/venv/bin:$PATH"
```

Run `backlogd` on the machine that runs `reserved`, pointed at the same
`reserved` socket. The CLI never touches the database; it talks to `backlogd`
over a Unix socket, found via `--socket`, else `BACKLOG_SOCKET`, else the
machine-wide `/run/backlog/backlogd.sock` if it exists, else
`$XDG_RUNTIME_DIR/backlogd.sock`. Every `backlog` command needs the daemon
running and exits 3 with `backlogd is not running` otherwise.

## Command reference

### `backlog type create`

```
backlog type create [--replace] [--priority=<priority>] [-N <k>] [-n <k> | -m] [--venv=<dir>] <name> <requirements> -- <script>
```

| Option / argument         | Meaning |
|---------------------------|---------|
| `<name>`                  | Name of the type. Tasks refer to it. |
| `<requirements>`          | Hardware one invocation needs, in the `reserved` constraint DSL, for example `type=cuda,ram=10000,sms=20`. |
| `-- <script>`             | The command and arguments to run. Everything after `--` is kept verbatim as an argument list. See [Scripts and placeholders](#scripts-and-placeholders). |
| `--replace`               | Overwrite an existing type of the same name. Without it, a duplicate name is an error. Pending tasks pick up the new definition. |
| `--priority=<priority>`   | Integer, higher runs first. Default 0. Ties run in submission order. |
| `-N <k>`                  | Arguments per task. Default: the highest `{N}` in the script, or 1. Same as parallel's `-N`. |
| `-n <k>`                  | Maximum arguments per command line, same as parallel's and xargs's `-n`. Must be a multiple of the arity. Default: the arity, so one task per invocation. See [Batching](#batching). |
| `-m`                      | As many tasks per command line as fit in `ARG_MAX`, same as parallel's `-m`. Excludes `-n`. |
| `--venv=<dir>`            | Directory with `bin/python` to put on the child's `PATH`. See [Virtual environment](#virtual-environment). |

### `backlog type list` and `backlog type show`

```
backlog type list
backlog type show <name>
```

`type list` prints one line per type: name, requirements, arity, batching
(`x3` for three tasks per command line, `fill` for `-m`), and the script.
`type show` prints every field of one type, including the script exactly as
it will be run.

### `backlog task create`

```
backlog task create [--async] [--dry-run] [--null] [-a <file>] [--colsep=<regex>] <type> [--] [<args...>]
```

| Option / argument  | Meaning |
|--------------------|---------|
| `<type>`           | The type to run. |
| `<args...>`        | Task arguments. Chunked into tasks by the type's arity. If omitted, arguments are read from stdin or `-a`, one per line. |
| `--`               | Ends option parsing, so arguments that start with `-` can follow. |
| `--async`          | Print the submission id and return immediately instead of watching. |
| `--dry-run`        | Print the tasks and the command lines they would produce. Write nothing. |
| `--null`           | Read input as NUL-separated arguments, like parallel's `--null`. For `find -print0`. |
| `-a <file>`        | Read arguments from `<file>` instead of stdin, like parallel's `-a`. |
| `--colsep=<regex>` | Each input line is one task; split it into arguments by `<regex>`, like parallel's `--colsep`. The column count must equal the arity. |

Without `--async`, `task create` watches the submission (see
[`task watch`](#backlog-task-watch)) and exits with the number of failed
tasks. The submitter's current directory is recorded with every task.

### `backlog task watch`

```
backlog task watch (<type> | --submission=<id>)
```

Attaches to a submission, or to a type, and prints each task as it finishes:

```
[ 12/100] 3f9a1c2e  audio/12.wav   success
[ 13/100] 8b07d4f1  audio/2.wav    failure  exit=1
```

With `--submission` (or `-s`), tasks that already finished are printed
first, so a watcher attached late sees the full picture, and the total is
the size of the submission. With a type, the watcher covers the type's
pending and running tasks at the moment it attaches plus any submitted while
it watches, so the total can grow; finished history is not replayed. A type
with nothing queued prints `<type>: nothing pending` and exits 0.

When every watched task has finished it prints `N succeeded, M failed` and
exits with `M` (capped at 253; 254 means more). `Ctrl-C` detaches without
affecting the tasks and prints how to reattach or cancel.

### `backlog task status`

```
backlog task status [--success|--failure|--pending|--in-progress|--cancelled] (<type> | --submission=<id>)
```

Lists tasks with their short id, arguments, state, and for failures the exit
code or signal. The state flags filter to one state. A task that will run
alone after a resubmit shows as `pending (solo)`.

### `backlog task clear`

```
backlog task clear [--success|--failure|--pending|--cancelled] (<type> | --submission=<id>)
```

Deletes tasks from the database, with their logs, and prints what was
deleted. With no state flag, every task that is not `in_progress` is deleted.
Running tasks are never cleared; cancel them first.

### `backlog task resubmit`

```
backlog task resubmit [--failure|--cancelled] [--batch] (<type> | --submission=<id>)
backlog task resubmit [--batch] <id>...
```

Moves finished tasks back to `pending`, keeping their ids. With no state flag,
both failed and cancelled tasks are resubmitted. This is backlog's
`--retry-failed`.

Resubmitted tasks run one at a time, even if their type batches, so a failed
batch is pulled apart and the task that caused the failure is isolated.
`--batch` resubmits them as ordinary tasks that may be batched again.

### `backlog task cancel`

```
backlog task cancel <id>...
backlog task cancel [--pending|--in-progress] (<type> | --submission=<id>)
```

Cancels tasks by id, or every selected task in the given state. Pending
tasks are cancelled immediately. Running tasks are killed by `backlogd` on its
next pass. See [Cancellation](#cancellation).

### `backlog task logs`

```
backlog task logs [--all] <id>
```

Prints the task's latest log: the command line that ran, then its stdout and
stderr. `--all` prints every run's log, oldest first.

### `backlog submission list`

```
backlog submission list [<type>]
```

Lists submissions, newest first, optionally for one type:

```
7d3e9b1a  transcribe  andrew  2026-12-02 14:03  98/100  1 failed
a41c0f77  upscale     maria   2026-12-02 13:50  40/40   0 failed
```

The columns are the short submission id, type, the user who submitted,
creation time, finished tasks over total, and the failed count (cancelled
tasks count as failed). On a machine-wide queue the user column is how you
tell whose work is whose.
This is how to recover an id after `task create --async`. A submission
disappears from the list once `task clear` has removed its last task.

### `backlogd`

```
backlogd [-t] [--db=<path>] [--listen=<path>] [--poll=<seconds>] [--socket=<path>] [--kill-grace=<seconds>]
```

| Option                   | Meaning |
|--------------------------|---------|
| `-t`                     | Echo each command line to stderr as it starts, like `parallel -t`. |
| `--db=<path>`            | Path to the sqlite database. Defaults to `BACKLOG_DB`, else `BACKLOG_HOME/backlog.db`, else the data directory. Only the daemon opens it. |
| `--listen=<path>`        | Socket the `backlog` CLI connects to. Defaults to `BACKLOG_SOCKET`, else the machine-wide or per-user runtime socket. |
| `--poll=<seconds>`       | How often to retry a refused reservation and check for new tasks. Default 1. |
| `--socket=<path>`        | The `reserved` socket, if it is not at the default location. |
| `--kill-grace=<seconds>` | How long a task gets after SIGTERM before SIGKILL, on cancel or shutdown. Default 10. |

Task and submission ids are UUIDs. Anywhere one is accepted, any unique
prefix works.

## Daemon

`backlogd` runs as a systemd service on Linux, machine-wide or per user, as a
launchd agent on macOS, or directly from the command line. One daemon per
queue; the queue should be as wide as the hardware it schedules. The CLI
reaches the daemon only through its socket, and the daemon records who
submitted from the kernel's peer credentials, never from anything the CLI
sends. On a shared machine every task runs as the daemon's account and every
submitter can see and manage every task; see the trust model in
[INSTALL.md](INSTALL.md).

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
forks the task's process with `Reservation.popen()`, so the child inherits a
copy of the lease and the device visibility environment (for example
`CUDA_VISIBLE_DEVICES`). The daemon then closes its own copy. The lease is a
file descriptor, and `reserved` returns the capacity when the last copy
closes, which is when the child exits, however it exits. So the hardware
stays accounted for exactly as long as the process using it is alive, even
if `backlogd` itself crashes.

If `reserved` restarts, every lease is lost and backlog can no longer promise
collision avoidance. To notice this, `backlogd` holds one zero-size sentinel
reservation of its own and checks it on every pass. When the sentinel
expires, `backlogd` kills its children and exits non-zero. The service
manager can restart it, and the startup sweep below marks the interrupted
tasks as failed.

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
lock     = flock(db_path + ".lock", exclusive)   # exit if already held
db       = open(db_path)
sentinel = Reservation("backlogd").__enter__()   # marker: claims no devices

# startup sweep
for task in db.tasks(state=in_progress):
    task.state = failure
    task.exit_code = None

running = []                                     # (batch_tasks, child, log)

loop forever:
    sentinel.check()                             # raises if reserved restarted -> kill children, exit 1

    # honour cancel requests
    for tasks, child, _ in running:
        if any(t.cancel_requested for t in tasks):
            killpg(child.pid, SIGTERM)

    # reap finished children
    for tasks, child, log in running:
        if child.poll() is not None:
            for t in tasks:
                t.exit_code = child.returncode   # negative means signal
                if t.cancel_requested:        t.state = cancelled
                elif any cancel in tasks:     t.state = pending   # batch-mate was cancelled
                elif child.returncode == 0:   t.state = success
                else:                         t.state = failure
            log.close()
            running.remove(...)                  # child's exit released the lease

    # strict priority: only ever consider the head of the queue
    head = db.first_pending(order_by=[priority desc, submitted asc])
    if head is None:
        sleep(poll_interval)
        continue

    type  = db.type(head.type)
    batch = [head] if head.solo else \
            [head] + db.next_pending(type=head.type, cwd=head.cwd, priority=head.priority,
                                     solo=False, limit=type.tasks_per_invocation - 1)
    batch = trim_to_arg_max(type.script, batch)  # -m fills up to here; -n stops earlier

    try:
        with Reservation("backlog:" + head.id, *parse(type.requirements)) as r:
            argv = render(type.script, batch)    # {} -> all args, {1} -> head args, modifiers applied
            env  = venv_env(type.venv) if type.venv else os.environ
            log  = open(log_path(head.id, provisional), "w")
            log.write(shell_quote(argv) + "\n")  # like parallel -t
            if trace: stderr.write(shell_quote(argv) + "\n")
            try:
                child = r.popen(argv, cwd=head.cwd, env=env, stdout=log, stderr=log,
                                process_group=0, preexec_fn=set_pdeathsig_if_linux)
            except FileNotFoundError:  mark(batch, failure, exit_code=127); continue
            except PermissionError:    mark(batch, failure, exit_code=126); continue
            rename(log, log_path(head.id, child.pid))
        # leaving the with closes our lease copy; the child holds the other
    except DaemonNotRunningError:
        for _, child, _ in running: killpg(child.pid, SIGKILL)
        exit(1)                                  # reserved went away
    except ReservationError:
        sleep(poll_interval)                     # head does not fit yet; wait
        continue

    if not db.claim(batch, pid=child.pid, log=log.name):   # rows changed under us
        killpg(child.pid, SIGKILL); continue
    running.append((batch, child, log))
```

Timeouts and automatic retries are deliberately left out of the first version.
