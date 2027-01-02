"""Run with python3 -m unittest tests.test_tui; no pytest, daemon or GPU needed."""

import json
import io
import os
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree
from unittest.mock import patch

from backlog.tui.runtime import MockSource, Poller, Received, Session
from backlog.tui.snapshot import Outcomes, Snapshot, Window
from backlog.tui.view import Style, UiState, metrics, progress_text, reconcile, render, update

FIXTURES = Path(__file__).parent / "fixtures" / "tui"
SMALL = (80, 25)  # the mock has five devices (four GPUs and the CPU), one row over 80x24


def snapshot(name="overview.json"):
    return Snapshot.from_dict(json.loads((FIXTURES/name).read_text()))


class TuiTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = snapshot()

    def test_shared_device_highlight_is_only_the_selected_allocation(self):
        selected = render(self.snapshot, UiState(selected_reservation="rsv-b2"), (100, 32))
        selected_rows = [i for i, row in enumerate(selected.cells) if any(c.style == Style.SELECTED for c in row)]
        self.assertEqual(selected_rows, [9])  # GPU 2 only, not every reservation on that device.
        row = selected.cells[9]
        self.assertTrue(any(c.style == Style.RESERVED for c in row))
        self.assertTrue(any(c.style == Style.FREE for c in row))
        multi = render(self.snapshot, UiState(selected_reservation="rsv-a1"), (100, 32))
        self.assertEqual([i for i, row in enumerate(multi.cells) if any(c.style == Style.SELECTED for c in row)], [7, 8])

    def test_reservation_input_order_does_not_move_budget_segments(self):
        state = UiState(selected_reservation="rsv-shell")
        before = render(self.snapshot, state, (100, 32))
        after = render(replace(self.snapshot, reservations=tuple(reversed(self.snapshot.reservations))), state, (100, 32))
        self.assertEqual(before.cells[7:11], after.cells[7:11])

    def test_active_work_distinguishes_same_recipe_runs_and_marks_clipping(self):
        base = self.snapshot.reservations[1]
        reservations = tuple(replace(base, id=f"lease-{i}", work=f"csp: captions/episode{i:02}.json") for i in range(4))
        frame = render(replace(self.snapshot, reservations=reservations), UiState(), (100, 40))
        active = frame.text().split("ACTIVE RESERVATIONS", 1)[1]
        for i in range(4):
            self.assertIn(f"csp: captions/episode{i:02}.json", active)
        long = replace(base, work="csp: "+"episode-"*40+".json")
        frame = render(replace(self.snapshot, reservations=(long,)), UiState(), SMALL)
        active = frame.text().split("ACTIVE RESERVATIONS", 1)[1]
        self.assertIn("csp: episode-", active)
        self.assertIn("...", active)
        self.assertIn("4m 00s", active)

    def test_completion_metrics_use_total_completions_and_coverage(self):
        o = Outcomes("x", 2, 1, 20)
        self.assertEqual(metrics(o, Window(15, 900, (o,))), ("66.7%", "33.3%", "0.20"))
        self.assertEqual(metrics(o, Window(15, 360, (o,))), ("66.7%", "33.3%", "0.50"))
        empty = Outcomes("x", cancelled=5)
        self.assertEqual(metrics(empty, Window(15, 900, (empty,))), ("--", "--", "0.00"))
        self.assertEqual(metrics(empty, None), ("--", "--", "--"))

    def test_unknown_history_and_resources_are_not_shown_as_zero(self):
        unknown = replace(self.snapshot, windows=(), resources_at=None)
        frame = render(unknown, UiState(), (100, 32))
        self.assertIn("outcomes unknown", frame.text())
        self.assertIn("unknown", "".join(c.char for c in frame.cells[7]))
        self.assertNotIn(Style.FREE, {c.style for c in frame.cells[7]})

    def test_selection_survives_reordering_but_not_a_replacement_lease(self):
        state = UiState(selected_reservation="rsv-a1", details=True)
        reordered = replace(self.snapshot, reservations=tuple(reversed(self.snapshot.reservations)))
        self.assertEqual(reconcile(state, reordered), state)
        finished = reconcile(state, snapshot("completed.json"))
        self.assertIsNone(finished.selected_reservation)
        self.assertFalse(finished.details)
        self.assertNotIn(Style.SELECTED, {c.style for row in render(snapshot("completed.json"), finished, (100, 32)).cells for c in row})

    def test_refresh_is_separate_from_input_and_the_display_clock(self):
        session = Session(UiState(selected_reservation="rsv-a1"))
        session.accept(Received(10, snapshot=self.snapshot))
        self.assertIsNotNone(session.frame(10, (100, 32)))
        self.assertIsNone(session.frame(10.1, (100, 32)))
        session.key("DOWN")
        self.assertEqual(session.state.selected_reservation, "rsv-shell")
        self.assertIsNotNone(session.frame(10.1, (100, 32)))
        self.assertIsNotNone(session.frame(11, (100, 32)))
        session.accept(Received(12, snapshot=self.snapshot))  # unchanged cached snapshot
        self.assertIn("snapshot 0m 02s old", session.frame(12, (100, 32)).text())

    def test_replay_retains_stale_frame_and_recovers(self):
        source = MockSource.load(FIXTURES/"replay.json")
        session = Session(UiState(selected_reservation="rsv-a1"))
        for index in range(6):
            try:
                session.accept(Received(index, snapshot=source.fetch()))
            except ConnectionError as exc:
                session.accept(Received(index, error=str(exc)))
            frame = session.frame(index, (100, 32))
            if index in (3, 4):
                self.assertIn("STALE / DISCONNECTED", frame.text())
                self.assertEqual(session.state.selected_reservation, "rsv-a1")
                self.assertIn("143 queued", "".join(c.char for c in render(session.snapshot, session.state, (100, 32)).cells[1]))
        self.assertIsNone(session.error)
        self.assertIsNone(session.state.selected_reservation)
        self.assertIn("142 queued", frame.text())

    def test_resize_and_terminal_data_are_bounded_and_escaped(self):
        hostile = replace(self.snapshot, host="<host>&\x1b[31m\n", queues=(replace(self.snapshot.queues[0], recipe="long"*100),))
        for size in ((100, 32), SMALL, (42, 10)):
            frame = render(hostile, UiState(), size)
            self.assertEqual((frame.width, frame.height), size)
            self.assertTrue(all(32 <= ord(c.char) < 127 for row in frame.cells for c in row))
            ElementTree.fromstring(frame.svg())
        self.assertIn("Resize terminal", render(hostile, UiState(), (42, 10)).text())
        self.assertIn("&lt;host&gt;&amp;", render(hostile, UiState(), (100, 32)).svg())

    def test_window_and_focus_are_local_input_state(self):
        state = UiState()
        self.assertEqual(update(state, "END", self.snapshot).selected_reservation, "rsv-b2")
        self.assertEqual(update(state, "HOME", self.snapshot).selected_reservation, "rsv-a1")
        state = update(state, "w", self.snapshot)
        self.assertEqual(state.window_minutes, 60)
        state = update(state, "TAB", self.snapshot)
        state = update(state, "DOWN", self.snapshot)
        self.assertEqual((state.focus, state.selected_recipe), ("queues", "upscale_1080"))
        self.assertTrue(update(state, "q", self.snapshot).quit)

    def test_tab_has_one_current_row_and_preserves_inactive_selections(self):
        titles = {"reservations": "ACTIVE RESERVATIONS", "queues": "PROGRESS", "upcoming": "UP NEXT"}
        for group in ("recipes", "submissions"):
            for size in (SMALL, (160, 40)):
                initial = UiState(selected_reservation="rsv-a1", selected_recipe="upscale_1080",
                                  selected_submission="a12f0001-upscale", selected_task="3a0c6e21", progress_group=group)
                state = initial
                budgets = render(self.snapshot, state, size).cells[7:7+len(self.snapshot.devices)]
                for _ in range(3):
                    with self.subTest(group=group, size=size, focus=state.focus):
                        frame = render(self.snapshot, state, size)
                        headings = [row for row in frame.cells if any(c.style == Style.FOCUSED_HEADER for c in row)]
                        self.assertEqual(len(headings), 1)
                        self.assertIn(titles[state.focus], "".join(c.char for c in headings[0]))
                        cursors = [row for row in frame.cells if "".join(c.char for c in row).startswith("> ")]
                        self.assertEqual(len(cursors), 1)
                        self.assertTrue(all(c.style == Style.ROW for c in cursors[0]))
                        remembered = [row for row in frame.cells if "".join(c.char for c in row).startswith(". ")]
                        self.assertEqual(len(remembered), 2)
                        self.assertTrue(all(c.style == Style.DIM for row in remembered for c in row))
                        self.assertEqual(frame.cells[7:7+len(self.snapshot.devices)], budgets)
                    state = update(state, "TAB", self.snapshot)
                self.assertEqual(state, initial)

    def test_empty_focused_table_still_has_a_visible_heading(self):
        empty = replace(self.snapshot, queues=(), submissions=(), submission_count=0, upcoming=(), reservations=())
        for focus in ("queues", "upcoming", "reservations"):
            with self.subTest(focus=focus):
                frame = render(empty, UiState(focus=focus), SMALL)
                self.assertEqual(sum(any(c.style == Style.FOCUSED_HEADER for c in row) for row in frame.cells), 1)
                self.assertNotIn(Style.ROW, {c.style for row in frame.cells for c in row})

    def test_progress_and_up_next_fit_minimum_screen_in_both_groupings(self):
        for group in ("recipes", "submissions"):
            with self.subTest(group=group):
                frame = render(self.snapshot, UiState(progress_group=group), SMALL)
                for title in ("PROGRESS", "UP NEXT", "ACTIVE RESERVATIONS"):
                    self.assertIn(title, frame.text())
                self.assertIn("a12f0001", frame.text())
                self.assertIn("bhd2/BHD002-8.mp4", frame.text())
                self.assertIn("46/50 92%" if group == "recipes" else "4/8 50%", frame.text())
                self.assertIn("q quit", "".join(c.char for c in frame.cells[-1]))

    def test_progress_group_switch_and_queue_navigation_preserve_identities(self):
        state = UiState(focus="queues", selected_recipe="upscale_1080")
        state = update(state, "g", self.snapshot)
        state = update(state, "DOWN", self.snapshot)
        self.assertEqual(state.selected_submission, "a12f0001-upscale")
        state = update(state, "g", self.snapshot)
        self.assertEqual(state.selected_recipe, "upscale_1080")
        state = update(state, "g", self.snapshot)
        self.assertEqual(state.selected_submission, "a12f0001-upscale")
        state = update(state, "TAB", self.snapshot)
        self.assertEqual(state.focus, "upcoming")
        state = update(state, "DOWN", self.snapshot)
        self.assertEqual(state.selected_task, "3a0c6e21")
        self.assertEqual(update(state, "s", self.snapshot), state)
        state = replace(state, details=True)
        self.assertIn("bhd2/BHD002-8.mp4", render(self.snapshot, state, (100, 32)).text())
        refreshed = reconcile(state, snapshot("completed.json"))
        self.assertIsNone(refreshed.selected_task)
        self.assertFalse(refreshed.details)
        self.assertEqual(refreshed.selected_submission, "a12f0001-upscale")

    def test_progress_counts_tasks_and_old_payloads_report_unknown(self):
        q = self.snapshot.queues[0]
        self.assertEqual(progress_text(q.progress).split()[0], "46/50")
        details = render(self.snapshot, UiState(focus="queues", selected_recipe=q.recipe, details=True), (100, 32)).text()
        self.assertIn("38 succeeded; 6 failed; 2 cancelled", details)
        self.assertIn("resubmitting reopens", details)
        data = json.loads((FIXTURES/"overview.json").read_text())
        for q in data["queues"]:
            q.pop("progress")
        for key in ("upcoming", "submissions", "submission_count"):
            data.pop(key)
        old = Snapshot.from_dict(data)
        frame = render(old, UiState(), (100, 32)).text()
        self.assertIn("unknown", frame)
        self.assertIn("Queue preview unavailable", frame)
        self.assertIsNone(old.upcoming)
        data["queues"][0]["progress"] = dict(total=1, running_tasks=0, success=0, failure=0, cancelled=0)
        with self.assertRaisesRegex(ValueError, "progress total"):
            Snapshot.from_dict(data)

    def test_progress_inputs_are_clipped_and_the_bar_widens_with_the_terminal(self):
        narrow = render(self.snapshot, UiState(progress_group="submissions"), SMALL).text()
        wide = render(self.snapshot, UiState(progress_group="submissions"), (160, 40)).text()
        self.assertIn("4/8 50% [######.......]", narrow)
        self.assertIn("4/8 50% [################................]", wide)
        self.assertIn("bhd2/BHD002-7.mp4, bhd2/BHD002-8.mp4, bhd2/BHD002... 4/8", wide)  # clipped by the column
        self.assertIn("captions/ep02.json, captions/ep03.json  ", render(self.snapshot, UiState(), (160, 40)).text())
        self.assertIn("Running inputs", render(self.snapshot, UiState(), (160, 40)).text())
        data = json.loads((FIXTURES/"overview.json").read_text())
        for row in (*data["queues"], *data["submissions"]):
            row.pop("inputs", None)
            row.pop("truncated", None)
        old = render(Snapshot.from_dict(data), UiState(progress_group="submissions"), (160, 40)).text()
        self.assertIn("upscale_1080             --  ", old)
        state = UiState(focus="queues", progress_group="submissions", selected_submission="b24f0001-csp", details=True)
        self.assertIn("preview truncated): captions/ep02.json", render(self.snapshot, state, (160, 40)).text())
        self.assertIn("Inputs (running first): unknown", render(Snapshot.from_dict(data), state, (160, 40)).text())

    def test_pending_and_submission_details_escape_terminal_controls(self):
        upcoming = (replace(self.snapshot.upcoming[0], input="file\x1b[31m\nname"),)
        hostile = replace(self.snapshot, upcoming=upcoming)
        state = UiState(focus="upcoming", selected_task=upcoming[0].id, details=True)
        frame = render(hostile, state, SMALL)
        self.assertTrue(all(32 <= ord(c.char) < 127 for row in frame.cells for c in row))
        self.assertIn("file?[31m?name", frame.text())
        state = UiState(focus="queues", progress_group="submissions", selected_submission="a12f0001-upscale", details=True)
        self.assertIn("/work/video", render(self.snapshot, state, (100, 32)).text())

    def test_backlog_top_routes_mock_render_without_connecting_to_daemon(self):
        from backlog import cli

        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli.client, "Client", side_effect=AssertionError("mock must not connect")):
            code = cli.main(["top", "--mock", str(FIXTURES/"overview.json"), "--format", "text",
                             "--select", "rsv-b2"], out=out, err=err)
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("selected rsv-b2", out.getvalue())
        self.assertIn("Tasks/Min", out.getvalue())

    def test_backlog_top_is_interactive_by_default(self):
        from backlog import cli

        out, stdin = io.StringIO(), io.StringIO()
        out.isatty = lambda: True
        stdin.isatty = lambda: True
        with patch("backlog.tui.command.interactive", return_value=0) as run:
            code = cli.main(["top", "--mock", str(FIXTURES/"overview.json")], out=out,
                            err=io.StringIO(), stdin=stdin)
        self.assertEqual(code, 0)
        run.assert_called_once()

    def test_backlog_top_help_and_errors(self):
        from backlog import cli

        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(cli.main(["top", "--help"], out=out, err=err), 0)
        self.assertIn("backlog top", out.getvalue())
        self.assertIn("--mock", out.getvalue())
        self.assertEqual(err.getvalue(), "")
        for args, expected, message in ((["top"], 2, "requires a TTY"),
                                        (["top", "--bogus"], 2, "unrecognized arguments"),
                                        (["top", "--mock", str(FIXTURES/"overview.json")], 2, "requires a TTY")):
            with self.subTest(args=args):
                err = io.StringIO()
                self.assertEqual(cli.main(args, out=io.StringIO(), err=err, stdin=io.StringIO()), expected)
                self.assertIn(message, err.getvalue())

    def test_stale_header_replaces_old_text_and_quit_fits_small_screen(self):
        frame = render(self.snapshot, UiState(), SMALL, error="offline")
        self.assertEqual("".join(c.char for c in frame.cells[1]).rstrip(), "STALE / DISCONNECTED: offline")
        self.assertIn("q quit", "".join(c.char for c in frame.cells[-1]))

    def test_snapshot_rejects_duplicate_identities_and_naive_timestamps(self):
        data = json.loads((FIXTURES/"overview.json").read_text())
        data["reservations"].append(data["reservations"][0])
        with self.assertRaisesRegex(ValueError, "duplicate reservation"):
            Snapshot.from_dict(data)
        data["reservations"].pop()
        data["captured_at"] = "2026-12-23T20:00:00"
        with self.assertRaisesRegex(ValueError, "timezone"):
            Snapshot.from_dict(data)

    def test_worker_can_be_blocked_without_blocking_input(self):
        started, release = threading.Event(), threading.Event()
        snapshot_value = self.snapshot
        class Blocked:
            def fetch(self):
                started.set()
                release.wait(2)
                return snapshot_value
        poller = Poller(Blocked(), .01)
        poller.start()
        try:
            self.assertTrue(started.wait(1))
            session = Session()
            session.key("q")
            self.assertTrue(session.state.quit)
            self.assertTrue(poller.thread.is_alive())
        finally:
            release.set()
            poller.close()
        self.assertFalse(poller.thread.is_alive())

    def test_latest_snapshot_wins_without_a_backlog_of_frames(self):
        enough = threading.Event()
        original = self.snapshot
        class Changing:
            calls = 0
            def fetch(self):
                self.calls += 1
                if self.calls >= 3:
                    enough.set()
                return replace(original, host=str(self.calls))
        source = Changing()
        poller = Poller(source, .005)
        poller.start()
        try:
            self.assertTrue(enough.wait(1))
        finally:
            poller.close()
        result = poller.latest()
        self.assertEqual(result.snapshot.host, str(source.calls))
        self.assertIsNone(poller.latest())

    @unittest.skipUnless(os.name == "posix", "requires a POSIX terminal")
    def test_real_terminal_refresh_resize_input_and_restoration(self):
        import fcntl
        import pty
        import select
        import signal
        import struct
        import subprocess
        import sys
        import termios
        import time

        for terminal, ending in (("xterm-256color", "q"), ("xterm-256color", "SIGTERM"), ("vt100", "q")):
            with self.subTest(terminal=terminal, ending=ending):
                master, slave = pty.openpty()
                baseline = termios.tcgetattr(slave)
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", SMALL[1], SMALL[0], 0, 0))
                process = subprocess.Popen(
                    [sys.executable, "-m", "backlog", "top", "--mock", str(FIXTURES/"overview.json"),
                     "--select", "rsv-a1", "--interval", "0.05"],
                    cwd=Path(__file__).resolve().parents[1], stdin=slave, stdout=slave, stderr=slave,
                    env={**os.environ, "TERM": terminal}, close_fds=True,
                )
                def until(marker):
                    captured = bytearray()
                    deadline = time.monotonic()+3
                    while time.monotonic() < deadline and marker not in captured:
                        if select.select([master], [], [], .05)[0]:
                            try:
                                captured.extend(os.read(master, 65536))
                            except OSError:
                                break
                        if process.poll() is not None:
                            break
                    self.assertIn(marker, captured, repr(bytes(captured[-1000:])))
                try:
                    until(b"143 queued")
                    for heading in (b"PROGRESS [focus]", b"UP NEXT [focus]", b"ACTIVE RESERVATIONS [focus]"):
                        os.write(master, b"\t")
                        until(heading)
                    os.write(master, b"w")
                    until(b"60m:")
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 100, 0, 0))
                    os.kill(process.pid, signal.SIGWINCH)
                    until(b"Tasks/Min")
                    if ending == "q":
                        os.write(master, b"q")
                    else:
                        os.kill(process.pid, signal.SIGTERM)
                    # A PTY, like a pipe, must be drained while waiting for exit;
                    # a resize can produce more output than its kernel buffer.
                    deadline = time.monotonic()+3
                    while process.poll() is None and time.monotonic() < deadline:
                        if select.select([master], [], [], .05)[0]:
                            try:
                                os.read(master, 65536)
                            except OSError:
                                break
                    self.assertEqual(process.wait(timeout=.5), 0)
                    # macOS can set the transient PENDIN flag when descriptors
                    # close. A shell's next read clears it; verify that read and
                    # the restored canonical input behavior before comparing.
                    os.write(master, b"restored-input\n")
                    self.assertTrue(select.select([slave], [], [], .5)[0])
                    self.assertEqual(os.read(slave, 1024), b"restored-input\n")
                    self.assertEqual(termios.tcgetattr(slave), baseline)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=3)
                    os.close(master)
                    os.close(slave)


if __name__ == "__main__":
    unittest.main()
