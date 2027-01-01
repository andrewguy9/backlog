# Ideas from the first trial

A few days of real use on a four-GPU host, upscaling video and running a
captioning model, produced this list. Each idea has the same four parts:
why we want it, a situation from the trial that shows the gap, how it would
be built against the daemon as it stands, and what it looks like from the
terminal. PLAN.md says how the tool works today; BACKLOG.md lists what is
unfinished in the modes we have; this is what the trial says the tool is
missing.

Where an idea needs a decision, the decision is written down as one. The
order below is the order we would build them in: the first four fix what hurt
during the trial, the next two are scheduling policy, the last three are
ergonomics that get more expensive the longer they wait.

Terminology: the thing created with `type create` is called a *recipe* below,
because idea 6 renames it, and because writing "the type's `type=cuda`" in a
design document is the problem idea 6 describes.

## 1. Pause and resume

### Why we want it

The daemon takes every free device the moment it has pending work. That is
what it is for, and it also means there is no quiet moment to run anything
else, restart `reserved`, or upgrade the venv. A queue needs an off switch
that is not "kill the daemon and lose the running tasks".

### An example situation

Forty upscales are queued. `reserved` needs a restart to pick up a new
config. Today the choice is to let the queue drain for hours, or to restart
`reserved` under the daemon and fail every running task with signal 15, then
`task resubmit --failure`. A pause lets the running tasks finish, holds the
rest, and the restart happens in the gap.

### Technical feasibility

Small. The machine already makes every launch decision from a *view* that the
shell reads from the database before each `update` call (PLAN 7.3). Pause is
one more fact in the view.

- A `daemon` key-value table in the database with one row, `paused = 0|1`.
  Storing it in the database rather than in the machine's state means it
  survives a daemon restart, and `status` (idea 3) can show it.
- Two `Store` methods, `pause()` and `resume()`, which the CLI calls over the
  socket like every other request. They write the row and return the counts
  of running and pending tasks.
- In `update`, `Tick` with `view.paused` set emits no `ReserveAndSpawn`.
  Nothing else changes: child exits are reaped, claims are confirmed, cancels
  are honoured, the sentinel is checked.

Running tasks are never touched by pause; that is what makes it safe to use
before maintenance. Tests are a few lines calling `update` with a paused
view, plus one against the real daemon showing that a pending task is not
launched until `resume`.

**Decision:** pause is an uid-scoped fact like everything else in the store.
In single-user mode that is one flag; in a future multi-user mode an
administrator's pause would be a different thing and gets designed then.

### User experience examples

```
$ backlog pause
paused: 2 running, 38 pending; running tasks finish, nothing new starts
$ backlog task watch upscale_1080        # watch the two finish
...
$ sudo systemctl restart reserved        # or whatever the host needs
$ backlog resume
resumed: 38 pending
```

`backlog status` (idea 3) shows `PAUSED` on its first line while the flag is
set, so a queue that mysteriously does nothing has an obvious explanation.

## 2. Live output

### Why we want it

A task's stdout and stderr go to one log file, and `task logs` fetches that
file once, whole. Until the task ends there is nothing to look at. When a
model loads for two minutes and then fails on a device string, you find out
after the two minutes, and only by polling. Running a command through the
queue should feel no blinder than running it by hand.

### An example situation

The first upscale through the queue failed with exit 1. The cause (a venv the
daemon did not have) was in the traceback, but the traceback was only
visible after the failure, so each guess cost a full model load. With live
output the first `ImportError` line would have appeared seconds after launch.

### Technical feasibility

Moderate, and there are two ways to do it.

**Polling with offsets** fits the protocol as it is: one request line, one
response line. `read_logs` grows an offset: `read_log(task_id, offset) ->
(text, new_offset, state)`. The CLI calls it every half second with the
offset it last saw, prints what comes back, and stops when `state` is
terminal and the file has been read to its end. The cost is one request per
poll per follower, each returning only new bytes. Latency is at most the poll
interval. This is how `task watch` already works, so there is nothing new in
the daemon beyond a seek.

**Streaming** would have the daemon push chunks as the file grows. It needs a
response that is many lines, a server loop that keeps a request open across
`select` iterations, and a notion of a subscriber on the file. All doable,
none of it present today.

**Decision:** polling with offsets. It reuses the request/response shape, the
daemon stays stateless between requests, and half a second of latency is
invisible against a model load.

One more thing belongs with this idea. Most task output is Python, and Python
block-buffers stdout when it is not a terminal, so "live" output would still
arrive in 8 KB lumps. The daemon should set `PYTHONUNBUFFERED=1` in the task
environment unless the recipe's own environment already sets it. Scripts in
other languages can use `stdbuf -oL` in the recipe.

### User experience examples

```
$ backlog task logs -f 68d0c0d3
./upscale.sh 1080 bhd2/BHD002-1.mp4 bhd2/BHD002-1_1080.mp4
Loading SeedVR2 7B ...
Traceback (most recent call last):
  ...
RuntimeError: Invalid device string: 'cuda:GPU-8999ca79-2402-c426-afbf-0d64aee6aa2c'
task 68d0c0d3: failure exit=1
```

`-f` follows a running task and returns when it ends, printing the outcome as
its last line, like `tail -f` that knows when to stop. On a finished task it
prints the log and the outcome and exits, so `-f` is always safe to type.

For a single task, `task create -f` submits and follows:

```
$ backlog task create -f upscale_1080 bhd2/BHD002-2.mp4
submission 9b1e2c7d, 1 task
./upscale.sh 1080 bhd2/BHD002-2.mp4 bhd2/BHD002-2_1080.mp4
Loading SeedVR2 7B ...
frame 120/4821 ...
```

With more than one task `-f` is refused with a usage error: interleaving
several logs is a different tool.

## 3. The status screen: `backlog top`

### Why we want it

The immediate questions are "where has my compute been allocated", "how
deep are my queues", "how long has my work been waiting", and "how much
work is finishing successfully". Today that means combining several commands
by hand. One screen should show the machine's reservations, active work,
pending queues and recent completion stats together. The primary
experience is a full-screen terminal UI, like `top`, launched with
`backlog top`.

The first version is for one account. Group work by recipe; an owner column
and multi-user policy are unnecessary for this milestone.

**Decision: reservation state first; measured usage later.** The first
milestone answers how much capacity has been reserved, using `reserved`'s
reservation state. Actual GPU activity and memory use are a later milestone
and do not hold up this screen.

The live integration details and runnable mock-rendering harness are in
[TUI_PLAN.md](TUI_PLAN.md).

### An example situation

Two recipes were queued, `csp_qwen` with hundreds of small tasks and
`upscale_1080` with a few large ones. Finding out which were running, how
long they had been running, and how much was left meant `task status` twice,
`submission list`, and `reserve-status`, then adding up columns by eye.

### Technical feasibility

Moderate. Queue counts and running tasks are already in the database;
device capacity and active reservations need a snapshot from `reserved`.
One `Store` method, `overview()`, returns the combined view:

- Daemon: pid, socket path, start time, and the latest sentinel check. Show
  the paused flag when pause/resume (idea 1) is available.
- Reservations: configured capacity and reserved amounts per device and
  resource, plus lease identities and labels. Use a structured status
  interface from `reserved`, adding or extending one if needed, rather than
  parsing the human-readable `reserve-status` output. Include visible
  reservations made outside backlog so the totals explain the machine.
- Allocation details: connect leases to running recipes and batches through
  their labels or retained launch metadata. The current launch result keeps
  pid and log path; device and lease metadata need to be exposed to this
  view. Each lease has a list of device allocations, each with its own
  resource amounts. Keep unmatched reservation labels visible.
- Per recipe: priority, pending count, running task count, running process
  count, and oldest current wait. A batch is one process and one reservation
  even when it contains many tasks; do not multiply its allocation by its
  task count.
- Running work: reservation identity, associated run/batch and task ids,
  recipe, the full set of selected devices, reservation age, runtime, pid
  and arguments. A reservation can span multiple devices.
- Recent completions: successful, failed and cancelled task attempts, success
  and failure percentages, and completion rates for the selected trailing
  window, both overall and per recipe. These are job-result statistics and belong in the
  first milestone; they do not depend on hardware utilization telemetry.
- Scheduler: the next task, its requirements, and whether the scheduler is
  paused or waiting for a reservation. Strict priority can hold later work
  behind a head that does not fit. Report the known state; a specific
  resource-shortage explanation requires evidence from `reserved`.

Current wait means time since the task most recently became pending. Store
a `queued_at` timestamp on creation, explicit resubmission and automatic
requeue; the original `submitted_at` is submission age, not the current
attempt's waiting time. Existing pending rows can use their submission time
as an explicitly approximate migration value. Start and completion time
predictions are deferred.

**Recent-results decision:** default to the last 15 minutes, with `w` cycling
through 15 minutes, 1 hour and 24 hours. Keep a compact summary near the top
and show `Success %`, `Fail %` and `Tasks/Min` alongside each recipe's queue.
Raw outcome counts remain in the recent summary and selection details.
A fast caption queue and a slow upscale queue should
have separate rates, even when the screen also shows a machine total.

Use explicit units and denominators:

- `Tasks/Min` is successful plus failed task-attempt completions per minute.
- `Success %` is successes divided by successes plus failures; `Fail %` is
  failures divided by the same total. Cancelled attempts are shown separately
  and excluded from the rate and both percentages. If no attempt succeeded
  or failed, both percentages are `--`, not 100% or 0%.
- A batch completing 20 task attempts contributes 20 task outcomes and one
  process completion. Do not call task throughput a process/run rate.
- Retries count as new attempts when they finish. Resubmitting a failed task
  must not erase the earlier failure from the recent window.

The current task rows cannot provide stable history: resubmission clears the
outcome and `finished_at`, and clearing tasks deletes the rows. Add a bounded,
durable history of task-attempt completion events containing event/attempt
identity, task id, recipe, run/batch identity where one exists, outcome and
recorded completion time. Record each event in the same transaction as the
outcome transition, once per attempt; reopening the TUI must not count it
again. Retain this history for at least the largest supported window,
independently of mutable
task rows. Migration cannot reconstruct already overwritten attempts.

Use one snapshot time for all window boundaries. Divide by the recorded
duration, not time since the TUI was opened. If only 6 minutes of history are
available for a 15-minute selection, label `6m recorded of 15m` and use those
6 minutes as the rate denominator. Persist the history coverage start time
across daemon restarts. With complete coverage and no completions, throughput
is zero; with unavailable history, show unknown.

**Device capacity grid:** rows are devices and columns are resource names as
`reserved` configures them. The vocabulary is open and differs by device: every
device has `ram` in MiB, a GPU adds `sms` and the CPU adds `threads`. All
resources stay visible together; there is no resource tab or selector. Each
cell contains the reserved amount over capacity and one proportional bar; a
device that does not have a column's resource shows `n/a`.

**Active reservation table:** one row is one reservation, with Reservation,
Work and Elapsed columns. Elapsed is the time the lease has been held.
Selecting a reservation highlights its precise share in every affected
device/resource bar above. A reservation spanning GPU 0 and GPU 1 highlights
both rows; on a shared device, only that reservation's allocation is
highlighted. The primary table does not need a Devices column. Exact device
identities and allocation amounts remain available in details.

Use a clearly labelled selection accent, such as amber with hatching, for
the selected reservation's portions; other reserved portions remain blue,
and unreserved capacity remains black. Selection is separate from usage
state. Keep segment ordering and bar totals fixed when the selection changes.
Show the selected reservation's identity beside the bar legend. Match the
selection by stable lease identity across refreshes; if that reservation
finishes, clear its highlight rather than moving it to an unrelated row.

Details also show the associated run and tasks. A reservation spanning two
devices remains one reservation row without multiplying its associated run
or task counts; each allocation contributes to its own device's capacity
bar. Device count, reservation count, run count and task count are distinct.

**First-milestone colors:** blue is reserved, with the selection accent above
for a selected reservation, and black is unreserved. These fills make no
claim about actual use. Normalize each bar to that device's
configured capacity for that resource. Unknown or unavailable reservation
data is labelled unknown, never drawn as zero reserved. Keep the snapshot
time visible.

**Later usage milestone:** retain the same grid and use the agreed four
states: green for reserved and used, red for used but unreserved, blue for
reserved and unused, black for unused and unreserved. Stack green, then red
and blue, then black. Red and blue can coexist. Determining these overlaps
requires usage attribution to reservations; aggregate totals alone are not
enough. Compute also needs a usage measure comparable with the reservation
budget before this can be presented as a measured partition.

**TUI decision:** `backlog top` refreshes in place every second and keeps the
machine summary, recent-results summary and reservation grid at the top.
Queue summaries and running work are visible underneath on the same screen.
An **Up next** table shows pending inputs in priority/FIFO task order, with
wait times and submission identities. A **Progress** table shows done/total,
percentage and a bar, with `g` switching between recipes and submissions.
Done includes successes, failures and cancellations among retained task rows;
retrying reopens a task and clearing removes it from these totals. Recent
attempt rates retain their separate windowed meaning. Task and submission
previews are bounded and labelled; queue and recipe totals remain complete.
Resources remain columns in the device grid; active reservations use the
separate table described above. Selection, keyboard focus and sorting survive
refreshes; a refresh does not jump the cursor or reset the current view.

The first milestone supports inspection:

- `Tab` moves keyboard focus between progress, up next and active reservations.
- `g` switches progress between recipes and individual submissions, preserving
  each group's selection.
- Arrow keys move the selection; `s` cycles relevant sort orders. Queues
  support priority, depth and oldest wait; reservations support elapsed age.
  Moving the reservation selection updates the linked budget-bar highlights.
- `w` changes the recent-results window for the summary and all per-recipe
  statistics together.
- `Enter` shows read-only details for the selected recipe or run, including
  requirements, reservation/device associations, arguments and task ids as
  applicable. Closing details returns to the same selection.
- `?` shows help. `q` or `Ctrl-C` exits the TUI and leaves jobs running.

Resize the layout with the terminal, keeping resource columns together and
using the available table area for scrolling long queues and running lists.
Show when the last snapshot was taken. On a connection loss after startup,
retain the last frame with a disconnected/stale label while retrying. Restore
the terminal when exiting. Pause, cancel and other job mutations are separate
features; this milestone needs only the observation commands above.

`backlog status` remains a one-shot text report for a quick check, piping or
logging. Both commands consume the same `overview()` snapshot, with the
terminal input and rendering layer separate from the scheduler. A full list
of historical tasks and recent submissions stays secondary to this compact
view of active work and recent outcomes.

### User experience examples

```
$ backlog top
backlogd pid 41812, up 2d 4h, ~/.backlog/backlogd.sock
reservation snapshot: 1s ago
2 running processes (3 tasks), 143 pending; oldest wait 3h 12m
last 15m: 58 succeeded, 3 failed, 2 cancelled
Success: 95.1%  Fail: 4.9%  Tasks/Min: 4.07

device  ram reserved                 sms reserved       threads reserved
cuda0   [@@@@@@@@@.] 47104/49152MiB   [@@@@@@@@..] 84/100  n/a
cuda1   [@@@@@@@@@.] 47104/49152MiB   [@@@@@@@@..] 84/100  n/a
cuda2   [#####.....] 22528/49152MiB   [########..] 75/100  n/a
cuda3   [..........]     0/49152MiB   [..........]  0/100  n/a
cpu     [##........] 16384/65536MiB   n/a                  [##........] 8/32
selected rsv-a1: @ selected reservation, # other reserved, . unreserved

recipe        pri  runs  pending  oldest wait  success %  fail %  tasks/min
upscale_1080   10     1        3       3h 12m      66.7%   33.3%       0.20
csp_qwen        0     1      140       2h 40m      96.6%    3.4%       3.87

active reservations
  reservation  work                  elapsed
> rsv-a1       upscale_1080           1h 12m
  rsv-shell    direct reserve           12m
  rsv-b2       csp_qwen (2 tasks)         4m

Tab focus  arrows select  s sort  w window  Enter details  ? help  q quit
```

The example uses `@` for the selected reservation, `#` for other reserved
capacity and `.` for unreserved capacity. The color rendering uses an amber
selection accent, blue and black. The `sms` capacity of 100 is an
illustrative configured budget, not measured GPU activity; `ram` is the MiB
figure from the `reserved` config.
Recent outcome counts and rates use the same window and include retry
attempts; the two cancelled attempts are separate from the 61 completions.

`backlog top` runs until detached. `backlog status` prints the same core
information once. If the daemon is unavailable at startup, either command
reports that and exits 3, as for every other command.

## 4. Interactive work through the coordinator: `backlog reserve`

### Why we want it

`reserved` refuses when the host is full; it does not queue. The daemon
re-reserves the instant a task ends. So once the queue is non-empty, a
`reserve ... -- my_script` typed by hand can never win the race, and the
person who owns the machine cannot use it. The coordinator has to be the way
in for interactive work too, and interactive work should outrank the queue.

### An example situation

Forty upscales queued, all four GPUs busy, and a new idea to try in a shell
with one GPU. Today: `reserve type=cuda,ram=20000 -- bash` fails at once;
`backlog pause`, wait for a task to end, race the daemon anyway. Wanted: ask
the coordinator for a GPU, wait in line at the front, get a shell with the
lease, and have the queue resume when the shell exits.

### Technical feasibility

Moderate. The pieces exist; the new part is handing a lease to a process the
daemon did not start.

- **A hold is a queue entry.** `backlog reserve <requirements> -- <command>`
  sends `hold(requirements)` over the socket and keeps the connection open.
  The daemon records a row that sorts ahead of every task (a `kind` column
  on `tasks`, or a separate `holds` table that the head query unions in).
  Scheduling is strict priority and never skips the head (PLAN 7.4), so
  while a hold is at the head, nothing new is launched; a refused
  reservation waits for the next child exit, exactly as for any head.
- **Granting.** When the hold is the head, `update` emits
  `ReserveAndHandoff(hold)` instead of `ReserveAndSpawn`. The runner takes
  the reservation, sends the lease descriptor to the CLI over the waiting
  connection with `socket.send_fds`, sends the environment the `reserve`
  launcher would set as the JSON response, and closes its own copy of the
  lease. Unix sockets carry descriptors; the reserved SDK's
  `adopt_inherited_lease` and its SCM_RIGHTS helper exist for this handoff,
  and the daemon's close-on-exec discipline is unaffected because the
  descriptor is passed deliberately, not inherited.
- **Running.** The CLI forks. The child execs the command with the lease
  environment and the descriptor, so the command runs in the user's
  terminal, with the user's tty and stdin, as `reserve` runs it today. The
  parent waits for it and keeps the socket open.
- **Done.** The hold ends when the connection closes: on the command's exit,
  on Ctrl-C while waiting, or if the CLI is killed. The server already
  multiplexes connections with `select`, so an idle open connection costs
  nothing; a closed one becomes a `HoldReleased` event and the row is
  finished. The capacity itself returns to `reserved` when the last lease
  copy closes, which is the command's exit, so the daemon's next tick sees
  it.

Only the server's request loop changes shape: a request whose answer arrives
later must not block the others. One outstanding hold per connection, parked
until the machine grants or the connection drops, is enough.

**Decision:** `backlog reserve` always runs a command; `-- bash` is the
interactive form. A variant that prints the environment for the shell to
adopt, in the style of `ssh-agent`, would leave the daemon unable to know
when the hold ends. A child exiting is the one signal that cannot be
forgotten.

**Decision:** a hold outranks every task but takes nothing away from a
running one unless the task is preemptible (idea 5). Without preemption, a
hold waits for the next task to finish, which on this host is minutes for
the captioner and an hour for an upscale; `status` says which.

### User experience examples

```
$ backlog reserve type=cuda,ram=20000 -- bash
waiting for type=cuda,ram=20000 behind 2 running tasks (Ctrl-C to withdraw)
  885f5197  upscale_1080  1h 12m
  7c0d41aa  csp_qwen         4m
granted cuda:GPU-8999ca79-... after 3m 10s
(env) andrewguy9@trainer1:~$ nvidia-smi -L
GPU 0: ... (UUID: GPU-8999ca79-...)
(env) andrewguy9@trainer1:~$ exit
released; queue resumes
```

Scripts work the same way: `backlog reserve type=cuda,ram=46000,sms=84
-- ./upscale.sh 1080 in.mp4 out.mp4`. The exit code of `backlog reserve` is
the command's. While a hold waits, `status` shows it at the top of the queue
as `hold  type=cuda,ram=20000  waiting 3m  (bash, pid 50112)`.

## 5. Opt-in preemption

### Why we want it

Some scripts are cheap to interrupt: they checkpoint, or they are short, or
redoing them costs less than making higher-priority work wait. Strict
priority scheduling can only use that fact if the script says so. With it, a
high-priority submission or a hold (idea 4) gets a device in seconds instead
of waiting for the longest running task to finish.

### An example situation

The captioner runs hundreds of four-minute tasks at priority 0. An urgent
upscale arrives at priority 10. Today it waits for the next captioner task to
end, which is fine. The reverse case is not: an hour-long upscale is running
and an urgent batch of captions arrives. If the upscaler had declared itself
preemptible (it writes its output atomically at the end, so a restart loses
only time), the daemon could stop it, run the captions, and start it again.

### Technical feasibility

Moderate; this is a scheduling-policy change and belongs in PLAN as a
section before code.

- **Declaration.** `recipe create --preemptible` sets a column on the recipe.
  The author of the script is the only person who knows whether a restart is
  safe, so it lives on the recipe, not on the submission.
- **Trigger.** In `update`, a `Refused` reservation for a head at priority
  `p` (a task or a hold) looks for a running batch whose recipe is
  preemptible, whose priority is strictly less than `p`, and which is not
  already being preempted. If one exists, pick the youngest, emit
  `Signal(pid, SIGTERM)`, and mark the batch *preempting*. The existing
  `--kill-grace` escalation to `SIGKILL` applies.
- **Outcome.** When the preempting batch exits, `Finish` records it as
  `preempted` rather than `failure`: the rows return to `pending` with their
  original rowids, so they are already at the front of their priority band
  and run next once the urgent work is done. The run's log file stays, as
  every run's does; `task logs --all` shows each attempt.
- **Rules that stop thrashing.** Strictly higher priority only, never equal.
  One preemption per refusal, then wait for the exit before trying the
  reservation again. A task preempted twice runs the third time as if it
  were not preemptible. `BACKLOG_ATTEMPT=n` in the task environment tells a
  script this is a restart.

Whole batches are preempted, because a batch is one process. The script's
contract is the one it already has for shutdown: handle `SIGTERM`, be gone
within the grace period, and be safe to run again.

**Decision:** if the daemon sent the signal, the outcome is `preempted`
whatever the script's exit status. A script that happened to finish in the
grace window is still recorded as preempted and rerun; the alternative, a
race on exit codes, is not worth the saved minute.

### User experience examples

```
$ backlog recipe create --preemptible upscale_1080 type=cuda,ram=46000,sms=84 -- ./upscale.sh 1080 {1} {1.}_1080.mp4
$ backlog task create --async upscale_1080 bhd2/*.mp4
submission 9b1e2c7d, 12 tasks
$ backlog recipe create --priority 10 csp_qwen_urgent type=cuda,ram=10000,sms=50 -- csp --actors {1} --characters {2} --character-assigner {3} {4}
$ backlog task create csp_qwen_urgent ep04.json cast.json assign.json out/
[1/1]  2d7a91c0  ep04.json ...  success
1 succeeded, 0 failed
$ backlog task status upscale_1080
885f5197  bhd2/BHD002-1.mp4  success
3a0c6e21  bhd2/BHD002-2.mp4  in_progress  attempt 2
...
```

Priority is a property of the recipe, so urgent work is a recipe of its own.
`task watch` prints `preempted` as an event line when it happens, and
`status` shows `attempt 2` beside a task that was restarted.

## 6. Rename "type" to "recipe"

### Why we want it

The word collides three times. `reserved`'s constraint grammar uses
`type=cuda` inside our requirements string, so a recipe's requirements say
`type=` and the recipe is itself "a type". `type` is a shell builtin, so
`type create` reads like a mistake in a terminal. And it is an ordinary
English word with a meaning that is not this one, so sentences like "the
type's type is cuda" appear in our own docs. The thing is a command template
with resource requirements. "Recipe" says that, and it collides with
nothing.

### An example situation

The trial's first question was "I'm a little confused with the type create
command". The confusion was partly the usage line, fixed since, and partly
that `type create upscale type=cuda,...` uses the word twice for two things.

### Technical feasibility

Mechanical, and wide. It touches the CLI nouns, the `Type` model class and
the `ByType` selector, the `types` table and the `tasks.type` and
`submissions.type` columns, the `get_type` and `put_type` methods, every
test, and every document. The schema is versioned and migrated forward on
open, so existing databases are renamed in place by the next version. The
protocol version bumps because method names change.

Alternatives considered: `job`, which usually means a running instance;
`command`, which collides with the script itself; `template`, which is
accurate but says nothing about the resource requirements.

**Decision:** `recipe`, as a clean break with no alias. There is one user
and no scripts to keep working. Doing it before a second user has shell
history is what makes it cheap.

### User experience examples

```
$ backlog recipe create upscale_1080 type=cuda,ram=46000,sms=84 -- ./upscale.sh 1080 {1} {1.}_1080.mp4
$ backlog recipe list
csp_qwen      type=cuda,ram=10000,sms=50  N=4  csp --actors {1} --characters {2} --character-assigner {3} {4}
upscale_1080  type=cuda,ram=46000,sms=84  N=1  ./upscale.sh 1080 {1} {1.}_1080.mp4
$ backlog task create upscale_1080 bhd2/BHD002-1.mp4
```

`task`, `submission` and the rest are unchanged.

## 7. Attaching and detaching

### Why we want it

`task create` watches its submission until it ends; Ctrl-C detaches and
prints how to reattach. Reattaching means remembering the submission id or
watching a whole recipe, and there is no way to watch everything in flight.
The friction is small per occurrence and constant.

### An example situation

Submit twelve upscales, detach to do something else, come back. The
submission id scrolled off; `submission list upscale_1080` finds it; `task
watch -s <id>` reattaches. Three commands for one intention, "show me how my
stuff is going".

### Technical feasibility

Trivial, on top of what `watch.py` already does.

- `backlog watch` with no arguments: a `ByAll` selector that watches every
  active task of the caller's uid and keeps growing as new submissions
  arrive, as the recipe form already grows.
- `task watch --last`: a `last_submission()` method, and the CLI resolves
  `--last` to it.
- `task create` prints `submission <id>, <n> tasks` as its first line, so a
  detach always leaves the id on screen.

Idea 3 removes most of the need, since the status screen is the usual answer
to "how is my stuff going".

### User experience examples

```
$ backlog task create upscale_1080 bhd2/*.mp4
submission 9b1e2c7d, 12 tasks
[1/12]  885f5197  bhd2/BHD002-1.mp4  success
^C
detached from submission 9b1e2c7d; backlog task watch --last to reattach, backlog task cancel -s 9b1e2c7d to cancel
$ backlog watch
[2/12]  3a0c6e21  bhd2/BHD002-2.mp4  success
[1/200] 7c0d41aa  csp_qwen ep03.json ...  success
```

## 8. Tab completion

### Why we want it

The command line has sub-commands, flags with values, recipe names, task ids
and submission ids, and a `--` whose position matters. Each of those is
something the shell could offer. Ids in particular are copied from one
command's output into the next, which completion turns into typing two
characters and a tab.

### An example situation

`backlog task logs 885f5197` after `backlog task status upscale_1080`: read
the id, type it. With completion, `backlog task logs 88<tab>` finishes it,
and `backlog task create ups<tab>` finishes the recipe name.

### Technical feasibility

Small, and standard. Two pieces:

- `backlog completion bash|zsh|fish` prints the shell's hook, which the user
  sources from their shell startup file. The static part, sub-commands and
  flags, is generated from the docopt usage text so it cannot drift.
- `backlog __complete <index> <words...>` is a hidden command the hook calls
  for dynamic values. It returns recipe names from `list_types`, task id
  prefixes and submission ids from the store, and defers to filename
  completion for positions that are arguments to a recipe. When the daemon
  is not running it returns nothing and exits 0, so completion never prints
  an error into a half-typed command.

### User experience examples

```
$ backlog ta<tab>
task
$ backlog task cr<tab>
create
$ backlog task create ups<tab>
upscale_1080
$ backlog task create upscale_1080 bhd2/BHD<tab>
bhd2/BHD002-1.mp4  bhd2/BHD002-2.mp4  ...
$ backlog task logs 88<tab>
885f5197
```

## 9. A recipe is a script: stubs and named placeholders

### Why we want it

Registering a recipe is really writing a new command: `upscale_1080 <video>`
is a program that exists only inside the daemon. Its arguments are described
in three places that do not know about each other. `backlog --help` explains
backlog's own arguments; `recipe show` prints the placeholders, `{1}` and
`{1.}`, which say where arguments go but not what they are; and the
underlying script's own `--help` describes the script's arguments, not the
recipe's. Working out which recipe argument becomes which script argument is
done on paper. The trial's author said this is a pain point and not
obviously solvable, and that is right. What follows is the most promising
direction, not a plan.

### An example situation

`csp_qwen` takes four arguments and passes them to four different flags of
`csp`. A week later, "which one was the character assigner" means `recipe
show`, reading `{3}` in the command line, and then `csp --help` to recall
what `--character-assigner` wants. Nothing says "argument 3 is the assigner
file".

### Technical feasibility

Two independent parts, both moderate, and the second depends on the first
to be worth having.

- **Named placeholders.** The script grammar (PLAN 6.2) accepts `{1}`,
  `{1.}` and the other GNU parallel forms. Adding `{video}` and `{video.}`,
  with arity derived from the distinct names in order of first appearance,
  changes the parser and the arity rule and nothing downstream: hydration
  already works on positions. A recipe written with names documents its own
  shape: `recipe show` prints `upscale_1080 <video>` and `csp_qwen <actors>
  <characters> <assigner> <episode>`. A one-line `--description` at creation
  completes the picture.
- **A stub per recipe.** Since a recipe is a command, make it one. On
  `recipe create`, the CLI writes an executable stub to `~/.backlog/bin/`
  named after the recipe, and INSTALL puts that directory on `PATH`. The
  stub is a few lines: `--help` prints the recipe's description, its named
  placeholders, its requirements and the underlying command line; anything
  else execs `backlog task create <recipe> -- "$@"`. `recipe create
  --replace` rewrites it. The CLI writes the stub rather than the daemon,
  because it is a convenience for the user's shell and the directory is the
  user's.

Shell completion (idea 8) comes per recipe for free, since the stub knows its
own arity and defers to filename completion. The script's own `--help` stays
the script's business; the stub explains the layer between it and the user,
which is the layer with no explanation today.

**Decision deferred.** Whether users think of `upscale_1080 x.mp4` as the
primary interface or as a shortcut changes how much the stub should do. A
week of use with named placeholders alone will tell.

### User experience examples

```
$ backlog recipe create --description "Upscale one video to 1080p; writes <video>_1080.mp4 beside it" \
    upscale_1080 type=cuda,ram=46000,sms=84 -- ./upscale.sh 1080 {video} {video.}_1080.mp4
$ backlog recipe show upscale_1080
upscale_1080 <video>
  Upscale one video to 1080p; writes <video>_1080.mp4 beside it
  requires  type=cuda,ram=46000,sms=84
  runs      ./upscale.sh 1080 {video} {video.}_1080.mp4
$ upscale_1080 --help
usage: upscale_1080 <video>...
Upscale one video to 1080p; writes <video>_1080.mp4 beside it
requires type=cuda,ram=46000,sms=84; runs ./upscale.sh 1080 {video} {video.}_1080.mp4
$ upscale_1080 bhd2/*.mp4
submission 9b1e2c7d, 12 tasks
[1/12]  885f5197  bhd2/BHD002-1.mp4  success
```
