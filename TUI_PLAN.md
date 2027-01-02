# Live TUI implementation outline

Build the status design in [IDEAS.md](IDEAS.md#3-the-status-screen-backlog-top)
around an immutable snapshot, a pure screen renderer and a terminal-owning
event loop. Poll data once a second while servicing keyboard input promptly.

The renderer and curses loop are exposed through `backlog top`, which now
reads live overview snapshots from `backlogd`. Explicit `--mock` mode still
makes no daemon requests. The screen observes the queue; it has no job-control
commands.

## 1. Keep the three boundaries explicit

| Boundary | Input and output | Location |
| --- | --- | --- |
| Snapshot | Versioned JSON to immutable typed objects | `backlog/tui/snapshot.py` |
| View | Snapshot + UI state + size + supplied time to styled terminal cells | `backlog/tui/view.py` |
| Runtime | Fetch results, keys and resize events to UI state and screen updates | `backlog/tui/runtime.py` |

`render(snapshot, state, (columns, rows), now=...)` has no socket, database,
terminal or clock calls. The resulting `Frame` can be printed as text,
exported as SVG, or painted by curses. All three use the same cells and style
identities, so an off-screen test exercises the terminal layout itself.

The existing `backlog.cli:main` console entry point dispatches `top` before
opening a daemon connection. `backlog/tui/command.py` owns its options and
defaults to interactive mode. `--format text`, `--format svg` or `--output`
selects a single off-screen frame. Mock mode loads only standard-library
dependencies; script parsing is imported when a command needs it.

UI state holds the selected reservation, recipe, submission and pending-task
identities, progress grouping, focused table, sort orders, statistics window
and details/help visibility. Data
refreshes reconcile identities without resetting sort or focus. If a lease
ends, clear its selection; do not select a different lease using the same
devices or table position. Budget segments have a stable identity order.

## 2. Agree on the snapshot contract

The fixture [overview.json](tests/fixtures/tui/overview.json) is a concrete
version-1 example of the overview payload:

- Capture time, reservation-source capture time, host and scheduler state.
- Devices with independently named resource capacities and units. A missing
  capacity is unknown; an unsupported resource is n/a.
- Reservations with stable lease identity, optional backlog run identity,
  associated task identities and a list of per-device resource allocations.
  A lease can span multiple devices; multiple leases can share one device.
- Per-recipe priority, running-process count, pending count and oldest
  current queue-entry time.
- Current task progress per recipe and submission: total, running tasks,
  successes, failures and cancellations. Done is the sum of terminal states.
- A bounded pending-task preview, ordered by the scheduler's priority/FIFO
  rule, including task/submission identities, wait time, cwd and input preview.
- Recent outcomes for all three windows, including the recorded coverage
  duration. Window switching is local and needs no extra request.

The renderer computes the selected lease's exact portion of each capacity
bar, alongside other reserved capacity and the unreserved remainder. It
shows over-capacity input explicitly instead of normalizing it into a
misleading full bar. Unknown reservation data does not become zero reserved.

`Success %` and `Fail %` use successful + failed task-attempt completions as
their common denominator. `Tasks/Min` uses the same completion total divided
by the recorded minutes, capped at the selected window length. Cancellations
are separate. Zero completions give `--` percentages and a zero rate when
coverage is known. Unknown coverage gives unknown rates. Counts remain in
the recent summary and selection details.

The progress panel switches between recipes and submissions with `g` (or
`--group submissions` for a saved frame). This counts retained task rows,
separately from time-windowed attempt outcomes. Retrying reduces done until
that task finishes again; clearing removes task rows from the denominator.
Submission rows expose current failure/cancellation counts; recipe rows retain
the recent percentages and Tasks/Min. Details show both kinds of counts.
Up next preserves priority descending and task rowid ascending, matching
`db.head`; a retried task retains its place but gets a new wait start.
Batching can combine nonadjacent pending tasks into a single invocation.

At the minimum size, each of progress, up next and active reservations has
one visible row and scrolls with keyboard selection. Additional height is
shared among the three tables; device budgets stay together above them.
Each progress group keeps its own selection. A pending task that leaves the
queue clears its selection without selecting the replacement row.
Only the focused table uses a yellow current row with a `>` cursor; remembered
selections in inactive tables are dim with `.` markers. A filled heading makes
focus visible even in an empty table. Monochrome terminals use bold reverse
video for focus. Tab does not change the selected reservation's budget bars.

## 3. Make rendering reproducible before connecting real data

These commands run from the repository root with Python 3.11+. Use the
installed `backlog` command, or replace `backlog` with `python3 -m backlog`
to run the same CLI straight from the checkout. Mock mode needs only the
standard library, with curses for interactive mode. No daemon or GPU access
is required.

```sh
# Inspect an exact static terminal frame.
backlog top --mock tests/fixtures/tui/overview.json \
  --select rsv-a1 --format text --size 100x32

# Inspect just the captioner's share of the shared GPU.
backlog top --mock tests/fixtures/tui/overview.json \
  --select rsv-b2 --format text --size 80x24

# Show progress for individual submissions in the same screen.
backlog top --mock tests/fixtures/tui/overview.json \
  --group submissions --format text --size 100x32

# Export the same styled cells for visual review.
backlog top --mock tests/fixtures/tui/overview.json \
  --select rsv-shell --size 100x32 --format svg --output /tmp/backlog-top.svg

# Render a disconnected frame without waiting or opening a terminal.
backlog top --mock tests/fixtures/tui/replay.json \
  --select rsv-a1 --format text --frame 3 --age 4 --size 100x32

# Run the actual input/refresh loop with changing mock data.
backlog top --mock tests/fixtures/tui/replay.json \
  --select rsv-a1 --interval 1 --loop

# Run the focused tests without optional project dependencies.
python3 -m unittest tests.test_tui -v
```

The replay holds the first snapshot for three polls, fails for two polls,
then supplies [completed.json](tests/fixtures/tui/completed.json). The old
upscale lease is replaced with a new identity on the same devices. This
tests both recovery and the rule against transferring a selection to an
unrelated reservation. `--loop` repeats the scenario; omit it to hold the
last frame. Static `--frame N` first applies earlier replay steps so a
failure frame retains the correct last good snapshot. `--age` advances the
display clock deterministically.

The renderer uses escaped ASCII for predictable cell widths and neutralizes
terminal control characters in displayed metadata. Full Unicode cell-width
support is a separate renderer improvement. The mock's four GPUs plus a CPU
fit 80x25; four devices fit 80x24. Smaller terminals get a resize message; all resource types stay
in columns. Larger device inventories currently require more rows. Keyboard
selection scrolls the queue and reservation viewports around the selected
identity. Device-grid scrolling can be added without changing this renderer
boundary.

## 4. The screen update loop

One worker owns the snapshot source. It has at most one request in flight
and one unread result. A new result replaces an unread old result. It waits
one polling interval after completing a fetch, avoiding catch-up bursts
after slow requests. The live source must apply finite connect, write and
read deadlines; the live source enforces one deadline per fetch, including
connection setup. Quitting shuts down an active read before joining the worker.

Only the main thread reads keys or calls curses:

```text
start one snapshot worker
enter curses, saving the terminal's original settings
while the user has not quit:
    consume the newest result, if one is available
    on success: reconcile selection and replace the displayed snapshot
    on error: retain the last snapshot and show disconnected/stale
    read the current terminal dimensions
    if data, selection, size or the displayed second changed:
        render a complete virtual Frame
        paint it into curses' virtual screen
        noutrefresh + doupdate to send only terminal differences
    read one key, waiting at most 50 ms
    apply the key locally; mark the next frame dirty
restore the terminal, then stop/join the bounded snapshot worker
```

`Session.accept`, `Session.key` and `Session.frame` expose one iteration for
tests. They take explicit monotonic times; tests need no sleeps or real
terminal. `Session` ages display values from the snapshot's server time and
elapsed monotonic time, avoiding client wall-clock skew. Re-reading an
unchanged cached snapshot does not reset its age. The polling worker never
touches curses, and the UI loop never waits for a network response.

The implemented harness supports Tab, arrows, Home/End, `g`, `s`, `w`, Enter,
Escape, `?`, `q` and Ctrl-C. SIGTERM also detaches. Curses restores the
screen, and a final termios restoration restores the original input flags on
normal exit and exceptions. Quitting stops observation only.
There is no job-control RPC in this milestone.

## 5. Live integration

`backlog/overview.py` combines one database read transaction with the most
recent reservation sample. `Store.overview()` returns the versioned plain
JSON dict through the existing protocol. `LocalStore.as_user()` preserves
the injected provider. Database reads remain on the daemon thread.

A daemon-owned sampler queries `reserved`'s structured status operation with
a 0.75-second deadline and a one-second interval after completion. It never
uses the daemon's database connection. It publishes device capacities,
lease identities and all per-device allocations. A failure preserves the
last valid reservation data, capture time and a separate source error.
The UI labels those bars stale; before the first successful sample it shows
unknown reservations. This RPC does not wait for the sampler. The daemon's
zero-size liveness sentinel can use any device type, including GPU-only hosts.

The runner retains the exact granted lease identity alongside the child
process. The producer associates that identity with all tasks sharing the
process/log, keeping batches distinct from tasks. Labels from outside
backlog remain visible. An unsampled new lease gets a row with its real
identity and task counts but no invented allocations; its next sample fills
in the bars. A cached previous attempt cannot attach to a new retry just
because its label contains the same task ID.

Schema 3 adds `queued_at`, an attempt generation and a bounded outcome ledger.
A trigger records one outcome per task/attempt in the transaction that makes
the task terminal, including cancellation, launch failure and orphan sweeps.
Events contain recipe, optional process/log identity, outcome and completion
time. Retries/requeues advance the generation and reset the queue-entry time.
Clearing tasks preserves their events. Events older than 24 hours are pruned
on completion; all three windows use one capture time and the persisted
history start. Migration starts new history rather than claiming knowledge
of overwritten attempts; preexisting pending wait times are unknown.
Restart the updated daemon to migrate; older daemon binaries reject schema 3.

The queue preview and progress fields extend snapshot version 1 additively;
they require no further database migration. Old clients ignore these fields,
and new clients label missing fields unknown with a daemon restart hint.
Recipe totals cover all retained rows. Up next includes the first 100 pending
tasks, and submission progress includes up to 100 submissions, active first.
Both limits are explicit in the UI. Input previews are capped at 512
characters with a truncation flag. Each progress row also carries an input
preview: a recipe's running task inputs, or a submission's first eight task
inputs ordered running, pending, finished; the same cap and flag apply. A type index supports recipe aggregation;
all preview/progress queries use the same overview read transaction.

The listener buffers partial nonblocking writes and applies backpressure to
clients with pending output. Requests/replies are limited to 16 MiB and up
to 128 connected clients. A peer that stops reading does not hold up other
clients or scheduling. Large log responses are subject to the same limit.

`backlog/tui/source.py` owns each bounded overview connection and decodes the
same `Snapshot.from_dict` used by mock files. Each poll uses a fresh socket;
failed streams are discarded. The UI polls independently of input, retains
the last full snapshot on disconnect and recovers automatically. An older
daemon without `overview` gets a restart hint. Startup unavailability exits 3.

```sh
backlog top
backlog top --socket /run/backlog/backlogd.sock --timeout 0.75
backlog top --format text
backlog top --format svg --output /tmp/backlog-top-live.svg
```

`backlog top --format text` provides the one-shot live report through the same
model and renderer. A separate `backlog status` alias can be added later.
Measured device utilization and device-grid scrolling remain later work.

## 6. Acceptance checks

- Multi-device and shared-device leases highlight only their own allocations.
- Percentages and Tasks/Min use one window and actual recorded coverage;
  retries retain earlier failures and cancellation does not inflate throughput.
- Pending tasks follow priority/FIFO across recipes and submissions. Current
  progress counts a batch's individual tasks, and recipes/submissions agree
  through retries, cancellation and clearing. Large queues/inputs stay bounded.
- Polling does not reset focus, sorting or selection; ended leases clear
  their highlight. A lost connection retains a visibly stale last frame.
- Input and quitting remain responsive during a blocked fetch. Results do
  not accumulate into an animation of obsolete snapshots.
- Minimum-size, smaller-size, long-label, unknown-data and empty-result
  fixtures render without out-of-bounds writes or terminal control injection.
- PTY smoke tests exercise actual curses initialization, input, repeated
  updates, resizing and terminal restoration. Off-screen exports verify
  exact geometry and styling without needing a GPU host.
- Socket tests verify the real overview contract, partial replies, a peer
  that stops reading, bounded failures, reconnects and quitting during a read.
  A CPU-only integration test runs real `reserved` and `backlogd`, checks
  live batch allocations and queue counts, exports a screen and verifies
  completion history after clearing tasks. The full daemon integration suite
  continues to exercise scheduling, cancellation, batches and restarts.
