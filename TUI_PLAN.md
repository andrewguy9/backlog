# Live TUI implementation outline

Build the status design in [IDEAS.md](IDEAS.md#3-the-status-screen-backlog-top)
around an immutable snapshot, a pure screen renderer and a terminal-owning
event loop. Poll data once a second while servicing keyboard input promptly.

The renderer and curses loop are exposed through `backlog top`. The current
prototype requires an explicit `--mock` source. Connecting it to `backlogd`
and adding durable outcome history remain implementation steps. Mock mode
makes no daemon requests and cannot change or cancel jobs.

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

UI state holds the selected reservation and recipe identities, focused
table, sort orders, statistics window and details/help visibility. Data
refreshes reconcile identities without resetting sort or focus. If a lease
ends, clear its selection; do not select a different lease using the same
devices or table position. Budget segments have a stable identity order.

## 2. Agree on the snapshot contract

The fixture [overview.json](tests/fixtures/tui/overview.json) is a concrete
version-1 example of the proposed overview payload:

- Capture time, reservation-source capture time, host and scheduler state.
- Devices with independently named resource capacities and units. A missing
  capacity is unknown; an unsupported resource is n/a.
- Reservations with stable lease identity, optional backlog run identity,
  associated task identities and a list of per-device resource allocations.
  A lease can span multiple devices; multiple leases can share one device.
- Per-recipe priority, running-process count, pending count and oldest
  current queue-entry time.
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

The prototype uses escaped ASCII for predictable cell widths and neutralizes
terminal control characters in displayed metadata. Full Unicode cell-width
support is a separate renderer improvement. The initial four-device layout
fits 80x24. Smaller terminals get a resize message; all resource types stay
in columns. Larger device inventories currently require more rows. Keyboard
selection scrolls the queue and reservation viewports around the selected
identity. Device-grid scrolling can be added without changing this renderer
boundary.

## 4. The screen update loop

One worker owns the snapshot source. It has at most one request in flight
and one unread result. A new result replaces an unread old result. It waits
one polling interval after completing a fetch, avoiding catch-up bursts
after slow requests. The live source must apply finite connect, write and
read deadlines; a worker alone does not make an unbounded RPC safe.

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

The implemented harness supports Tab, arrows, Home/End, `s`, `w`, Enter,
Escape, `?`, `q` and Ctrl-C. SIGTERM also detaches. Curses restores the
screen, and a final termios restoration restores the original input flags on
normal exit and exceptions. Quitting stops observation only.
There is no job-control RPC in this milestone.

## 5. Connect live data in small implementation steps

1. **Finish the snapshot producer and durable statistics.** Add `queued_at`
   and append-only, deduplicated attempt-outcome events in the same database
   transactions as task transitions. Aggregate counts over one snapshot
   time and return coverage information. Test cancellation, batches, retries,
   task clearing, daemon restarts and incomplete history.
2. **Add a reservation snapshot adapter.** Confirm the structured status
   interface available in `reserved`; extend it if it does not expose
   capacities, lease identities and per-device allocations. Correlate lease
   labels with backlog runs and preserve external reservation labels. Keep
   source freshness distinct from backlog's database snapshot time.
3. **Cache external reads outside the scheduler's critical path.** The
   current daemon services RPC synchronously in its scheduling/select loop.
   An overview request must not wait on a slow `reserved` call. A bounded
   sampler can publish the latest immutable reservation snapshot. Database
   work stays on the daemon thread or on a separately owned read connection;
   the TUI's worker does not borrow the daemon's connection.
4. **Expose `Store.overview()`.** Add the method to `Store`, which supplies
   the RPC method whitelist, and return a plain versioned dict that the
   existing JSON protocol can carry. Inject the runtime snapshot provider
   into `LocalStore` and preserve it in `as_user()`. Do not send the new
   dataclasses over RPC without registering them in the protocol. Add bounded
   response sizes and buffered partial writes: the present nonblocking
   listener calls `sendall`, which needs attention for a larger overview.
5. **Implement a worker-owned `LiveSource`.** Extend the blocking client
   with finite connection/read/write deadlines. Fetch the overview and
   decode it with the same `Snapshot.from_dict` used by fixtures. On timeout
   or disconnect, discard the connection and reconnect on the next poll;
   do not reuse a timed-out buffered reader. Preserve the last frame while
   reconnecting and make source shutdown bounded.
6. **Connect the public commands to live data.** `backlog top` already routes
   through the existing CLI to this renderer/loop. Use `LiveSource` when
   `--mock` is absent, add exit-3 behavior for initial daemon unavailability,
   and add `backlog status` to print one snapshot using the same model.
   Preserve `top --mock ... --format ...` for reproducing a screen from
   saved JSON. Until the adapter exists, bare `backlog top` reports that live
   data is not connected and gives the explicit mock option.

## 6. Acceptance checks

- Multi-device and shared-device leases highlight only their own allocations.
- Percentages and Tasks/Min use one window and actual recorded coverage;
  retries retain earlier failures and cancellation does not inflate throughput.
- Polling does not reset focus, sorting or selection; ended leases clear
  their highlight. A lost connection retains a visibly stale last frame.
- Input and quitting remain responsive during a blocked fetch. Results do
  not accumulate into an animation of obsolete snapshots.
- Minimum-size, smaller-size, long-label, unknown-data and empty-result
  fixtures render without out-of-bounds writes or terminal control injection.
- PTY smoke tests exercise actual curses initialization, input, repeated
  updates, resizing and terminal restoration. Off-screen exports verify
  exact geometry and styling without needing a GPU host.
- After live integration, one socket-level test verifies the real overview
  contract, bounded failures and reconnects; one daemon integration test
  verifies that viewing the screen does not stall scheduling.
