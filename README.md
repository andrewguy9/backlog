# Backlog

Backlog is a small set of command line tools for job management. You define
*types* of work along with the hardware each one needs, then submit *tasks* of
those types. `backlogd` runs as many tasks in parallel as your hardware allows.

Backlog is the queue in front of [reserved](https://github.com/andrewguy9/reserved).
`reserved` allowing for tasks to be scheduled on the hardware to improve
utilization.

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
is the series of command line arguments after `--`, with `@1..@9` standing in
for the task's arguments. The script is stored as an argument list and executed
directly, without a shell.

`backlog type create` has a few optional parameters:

```
backlog type create [--replace] [--priority=<priority>] <name> <requirements> -- <script>
```

Now we can submit tasks:

```bash
backlog task create [--replace] <type> <args...>
```

For our example:

```bash
backlog task create transcribe audio/*.wav
```

To check on progress:

```bash
backlog task status [--success|--failure|--pending|--in-progress] <type>
```

In our example:

```bash
backlog task status transcribe
1   audio/1.wav    success      exit=0
2   audio/2.wav    failure      exit=1
3   audio/3.wav    in_progress
4   audio/4.wav    in_progress
5   audio/5.wav    pending
...
100 audio/100.wav  pending
```

Each task has an integer id (the sqlite row id) that other commands accept
alongside the type name.

You can remove tasks from the database with `backlog task clear`:

```bash
backlog task clear [--success|--failure|--pending] <type>
```

Some time later, once everything has finished, we can clear the succeeded
tasks and resubmit the failed one:

```bash
backlog task clear --success transcribe
1   audio/1.wav
3   audio/3.wav
4   audio/4.wav
...
100 audio/100.wav

backlog task status transcribe
2   audio/2.wav    failure      exit=1

backlog task resubmit --failure transcribe
2   audio/2.wav    pending
```

## Task identity and `--replace`

A task is identified by its type and its arguments. Submitting
`transcribe audio/1.wav` twice refers to the same task. The second submission
is rejected unless `--replace` is given, in which case the old row is deleted
and a fresh pending task takes its place. A task that is currently
`in_progress` cannot be replaced; clear or wait for it first.

The same rule applies to types. `backlog type create` with an existing name is
rejected unless `--replace` is given. Replacing a type updates its
requirements and script; pending tasks of that type run with the new
definition.

## Working directory

Tasks are submitted from some working directory, and `backlogd` runs from a
different one. `backlog task create` records the submitter's current directory,
and `backlogd` starts the task's process in that directory, so relative paths
in the arguments and in the script's output behave exactly as they would if
you ran the command by hand.

## Exit codes and logs

Every finished task records the exit code of its process. Exit code 0 is
`success`; anything else, including death by signal, is `failure`.

`backlogd` captures each task's stdout and stderr to a per-task log file under
the backlog data directory. `backlog task logs <id>` prints them.

## Daemon

`backlogd` can be run as a launchd service on macOS, a systemd service on
Linux, or directly from the command line.

Tasks are recorded in a local sqlite file and move through a state machine:

```
pending
  |-> in_progress
        |-> success
        |-> failure
              |-> pending   (backlog task resubmit)
```

### Scheduling

Scheduling is strict priority. `backlogd` always looks at the highest priority
pending task (ties broken by submission order) and tries to reserve hardware
for it. If the reservation is refused, it waits and tries that same task again.
It does not look past the head of the queue for a smaller task that would fit.
This is simple and predictable, at the cost of some idle hardware while a large
task waits. A task whose requirements can never be satisfied blocks the queue.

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

running = {}                                   # task id -> (child, reservation)

loop forever:
    # reap finished children
    for id, (child, reservation) in running:
        if child.poll() is not None:
            task = db.task(id)
            task.exit_code = child.returncode
            task.state = success if child.returncode == 0 else failure
            reservation.release()
            del running[id]

    # strict priority: only ever consider the head of the queue
    task = db.first_pending(order_by=[priority desc, id asc])
    if task is None:
        sleep(poll_interval)
        continue

    type = db.type(task.type)
    try:
        reservation = sdk.Reservation(
            "backlog:" + str(task.id),
            constraints(type.requirements)).acquire()
    except ReservationUnavailable:
        sleep(poll_interval)                   # head does not fit yet; wait
        continue
    except ReservationExpiredError, ConnectionError:
        for child, _ in running.values(): kill(child)
        exit(1)                                # reserved went away

    argv  = substitute(type.script, task.args)  # @1..@9 -> task.args[0..8]
    log   = open(log_path(task.id), "w")
    child = reservation.popen(argv, cwd=task.cwd, stdout=log, stderr=log,
                              start_new_session=True,
                              preexec_fn=set_pdeathsig_if_linux)
    task.state = in_progress
    task.pid   = child.pid
    running[task.id] = (child, reservation)
```

Timeouts and automatic retries are deliberately left out of the first version.
