#!/usr/bin/env python3
"""The all-runs index scan must not hold up a run.

Regression: every StateWriter flush read and parsed every run file, so with
thousands of runs a new run's tasks sat "queued" until the first scan ended,
and each live run kept re-reading files that never change.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ringer
import ringer_pid

WAIT_S = 20.0  # only reached when something is broken


class RunIndexTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        (self.state / "runs").mkdir(parents=True)
        home = str(self.root / "home")
        env = unittest.mock.patch.dict(
            os.environ,
            {"HOME": home, "USERPROFILE": home, "RINGER_HOME": str(self.root / "ringer-home")},
        )
        env.start()
        self.addCleanup(env.stop)

    def record(self, run_id: str, **fields: object) -> Path:
        path = self.state / "runs" / f"{run_id}.json"
        state = {"run_id": run_id, "run_name": run_id, "state": "finished", "finished": True, **fields}
        path.write_text(json.dumps(state), encoding="utf-8")
        return path

    def listed(self) -> dict[str, str]:
        return {entry["run_id"]: entry["state"] for entry in ringer.scan_run_states(self.state)}

    @contextlib.contextmanager
    def counted_reads(self):
        read_text, reads = Path.read_text, []

        def counting(target: Path, *args: object, **kwargs: object) -> str:
            reads.append(target.name)
            return read_text(target, *args, **kwargs)

        with unittest.mock.patch.object(Path, "read_text", counting):
            yield reads


class ScanCacheTests(RunIndexTestCase):
    def test_an_unchanged_finished_run_is_read_once(self) -> None:
        self.record("old")
        with self.counted_reads() as reads:
            for _ in range(3):
                self.assertEqual({"old": "finished"}, self.listed())
        self.assertEqual(1, reads.count("old.json"))

    def test_a_changed_run_is_read_again(self) -> None:
        self.record("run", state="live", finished=False)
        self.assertEqual({"run": "live"}, self.listed())
        self.record("run")
        self.assertEqual({"run": "finished"}, self.listed())

    def test_a_run_that_dies_turns_died_although_its_file_does_not_change(self) -> None:
        self.record("run", state="live", finished=False, pid=os.getpid())
        self.assertEqual({"run": "live"}, self.listed())
        with unittest.mock.patch.object(ringer, "pid_is_alive", lambda *_args: False):
            self.assertEqual({"run": "died"}, self.listed())
        # "died" was said in that answer only, not remembered.
        self.assertEqual({"run": "live"}, self.listed())

    def twice(self) -> list[dict[str, str]]:
        """As read from the file, then as remembered."""
        return [self.listed(), self.listed()]

    def test_a_finished_run_whose_process_is_gone_stays_finished(self) -> None:
        self.record("done", pid=os.getpid())
        with unittest.mock.patch.object(ringer, "pid_is_alive", lambda *_args: False):
            self.assertEqual([{"done": "finished"}] * 2, self.twice())

    @unittest.skipIf(ringer.process_start_time(os.getpid()) is None, "no process start times here")
    def test_a_run_whose_pid_was_reused_is_died(self) -> None:
        self.record("run", state="live", finished=False, pid=os.getpid(), pid_start=1.0)
        self.assertEqual([{"run": "died"}] * 2, self.twice())

    @unittest.skipIf(ringer.process_start_time(os.getpid()) is None, "no process start times here")
    def test_a_run_from_an_earlier_boot_is_died(self) -> None:
        start = ringer.process_start_time(os.getpid())
        self.record(
            "run", state="live", finished=False, pid=os.getpid(), pid_start=start, pid_boot="earlier"
        )
        with unittest.mock.patch.object(ringer_pid, "process_boot_id", lambda: "this one"):
            self.assertEqual([{"run": "died"}] * 2, self.twice())

    def test_a_deleted_run_is_forgotten(self) -> None:
        kept, gone = self.record("kept"), self.record("gone")
        self.listed()
        gone.unlink()
        self.assertEqual({"kept": "finished"}, self.listed())
        self.assertEqual([kept], list(ringer._RUN_INDEX_CACHE[self.state / "runs"]))

    def test_a_half_written_file_is_read_again(self) -> None:
        path = self.record("run")
        whole, seen = path.read_bytes(), path.stat()
        path.write_bytes(b"{" + b" " * (len(whole) - 1))
        os.utime(path, ns=(seen.st_atime_ns, seen.st_mtime_ns))
        self.assertEqual({}, self.listed())
        # Same file, size and time as the unreadable one.
        path.write_bytes(whole)
        os.utime(path, ns=(seen.st_atime_ns, seen.st_mtime_ns))
        self.assertEqual({"run": "finished"}, self.listed())


class IndexRenderTests(RunIndexTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.renderer = ringer.ArtifactRenderer(self.state / "artifacts" / "mine.html")

    def entry(self, run_id: str, report: str | None = None, **fields: object) -> dict[str, object]:
        return {
            "run_id": run_id,
            "run_name": f"name <{run_id}>",
            "identity": "test-agent",
            "state": "finished",
            "pass": 1,
            "fail": 0,
            "elapsed_s": 61,
            "started_at": "",
            "artifact_path": str(self.reports / f"{run_id}.html"),
            "report_path": str(self.reports / report) if report else None,
            "report_ready": bool(report),
            "mtime": 1.0,
            **fields,
        }

    def rendered(self, entries: list[dict[str, object]]) -> str:
        """The kept renderer's page, checked against one that remembers nothing."""
        html = self.renderer.render_artifact_index_html(entries)
        fresh = ringer.ArtifactRenderer(self.state / "artifacts" / "mine.html")
        self.assertEqual(ringer.render_artifact_index_html(entries, renderer=fresh), html)
        return html

    @contextlib.contextmanager
    def linked(self):
        file_href, names = ringer.file_href, []

        def counting(path: Path) -> str:
            names.append(path.name)
            return file_href(path)

        with unittest.mock.patch.object(ringer, "file_href", counting):
            yield names

    def test_only_a_changed_run_has_its_links_worked_out_again(self) -> None:
        (self.reports / "there-report.html").write_text("report", encoding="utf-8")
        entries = [
            self.entry("live", state="live"),
            self.entry("there", "there-report.html"),
            self.entry("absent", "absent-report.html"),
            self.entry("died", state="died"),
        ]
        first = self.rendered(entries)
        entries[0] = dict(entries[0], elapsed_s=62, mtime=2.0)
        entries[1] = dict(entries[1], mtime=2.0)  # a rewrite that changes nothing shown
        with self.linked() as names:
            again = self.renderer.render_artifact_index_html(entries)
        self.assertEqual(["live.html"], names)
        self.assertNotEqual(first, again)
        self.assertEqual(again, self.rendered(entries))
        self.assertIn(">01:02<", again)

    def test_every_shown_field_counts_as_a_change(self) -> None:
        entry = self.entry("run", "run-report.html")
        self.rendered([entry])
        for field, value in (
            ("state", "died"),
            ("run_name", "renamed"),
            ("identity", "other"),
            ("pass", 2),
            ("fail", 1),
            ("elapsed_s", 7200),
            ("report_ready", False),
            ("artifact_path", None),
        ):
            entry = dict(entry, **{field: value})
            with self.subTest(field):
                self.rendered([entry])

    def test_a_report_that_is_not_html_is_linked_as_the_file_comes_and_goes(self) -> None:
        source = self.reports / "notes.md"
        entries = [self.entry("run", "notes.md")]
        absent = self.rendered(entries)
        source.write_text("first words", encoding="utf-8")
        present = self.rendered(entries)
        self.assertNotEqual(absent, present)
        source.write_text("second words, longer", encoding="utf-8")
        self.renderer.render_artifact_index_html(entries)
        [wrapper] = (self.state / "artifacts" / "view").rglob("*.html")
        self.assertIn("second words", wrapper.read_text(encoding="utf-8"))
        source.unlink()
        self.assertEqual(absent, self.rendered(entries))

    def test_a_deleted_run_leaves_the_kept_rows(self) -> None:
        entries = [self.entry("kept"), self.entry("gone")]
        self.rendered(entries)
        self.assertEqual(2, len(self.renderer._index_rows))
        self.rendered(entries[:1])
        self.assertEqual(1, len(self.renderer._index_rows))


class DashboardScanTests(RunIndexTestCase):
    def finished_runs(self, count: int) -> None:
        for number in range(count):
            path = self.record(f"run{number:02}")
            os.utime(path, (1_000_000 + number, 1_000_000 + number))

    def newest(self, limit: int) -> list[str]:
        return [run["run_id"] for run in ringer.scan_hud_run_states(self.state, limit=limit)]

    def test_only_the_selected_files_are_statted_by_path(self) -> None:
        self.finished_runs(20)
        (self.state / "runs" / "folder.json").mkdir()
        (self.state / "runs" / "notes.txt").write_text("{}", encoding="utf-8")
        stat, statted = Path.stat, []

        def counting(target: Path, *args: object, **kwargs: object) -> os.stat_result:
            statted.append(target.name)
            return stat(target, *args, **kwargs)

        with unittest.mock.patch.object(Path, "stat", counting):
            self.assertEqual(["run19", "run18", "run17"], self.newest(3))
        self.assertEqual({"run19.json", "run18.json", "run17.json"}, set(statted))

    def test_a_file_that_vanishes_mid_scan_is_skipped(self) -> None:
        self.finished_runs(3)
        scandir = os.scandir

        def vanishing(folder: object):
            with scandir(folder) as found:
                entries = list(found)
            (self.state / "runs" / "run01.json").unlink()
            return contextlib.nullcontext(entries)

        with unittest.mock.patch.object(os, "scandir", vanishing):
            self.assertEqual(["run02", "run00"], self.newest(3))

    def test_no_runs_folder_means_no_runs(self) -> None:
        self.assertEqual([], ringer.scan_hud_run_states(self.root / "nowhere"))


class RunEndingTests(unittest.TestCase):
    """RingerRunner.run() must reach stop(): it is what writes the final index."""

    def ran(self, work: unittest.mock.AsyncMock, **finish: object) -> list[str]:
        runner = unittest.mock.MagicMock(runtimes=[object()], dashboard=None)
        runner.lock, runner.kill_all_workers = threading.RLock(), unittest.mock.AsyncMock()
        runner.runtimes = [unittest.mock.MagicMock(status="pass")]
        runner._run_task = work
        runner.state_writer.artifact = None
        runner.state_writer.finish.configure_mock(**finish)
        with unittest.mock.patch.object(ringer, "print_summary"), contextlib.redirect_stdout(io.StringIO()):
            with contextlib.suppress(asyncio.CancelledError, OSError, ValueError):
                asyncio.run(ringer.RingerRunner.run(runner))
        return [c[0] for c in runner.state_writer.method_calls if c[0] in ("finish", "stop")]

    def test_every_way_out_stops_the_state_writer(self) -> None:
        mock = unittest.mock.AsyncMock
        self.assertEqual(["finish", "stop"], self.ran(mock()))
        self.assertEqual(["finish", "stop"], self.ran(mock(side_effect=asyncio.CancelledError)))
        self.assertEqual(["stop"], self.ran(mock(side_effect=ValueError)))
        self.assertEqual(["finish", "stop"], self.ran(mock(), side_effect=OSError("disk full")))


class BackgroundIndexTests(RunIndexTestCase):
    def setUp(self) -> None:
        super().setUp()
        taskdir = self.root / "task"
        taskdir.mkdir()
        log_path = taskdir / "worker.log"
        log_path.write_text("worker output\n", encoding="utf-8")
        self.runtime = ringer.TaskRuntime(
            task=ringer.TaskSpec(
                key="task", spec="Do the thing described here in full.", check="true", engine="mock"
            ),
            taskdir=taskdir,
            log_path=log_path,
            status="running",
            spec_short="do the thing",
        )
        self.index = self.state / "artifacts" / "index.html"
        self.writers: list[ringer.StateWriter] = []
        # The first scan reads, then holds its answer until released.
        self.scanning, self.release = threading.Event(), threading.Event()
        self.scans: list[str] = []
        scan = ringer.scan_run_states

        def held(state_dir: Path):
            entries = scan(state_dir)
            self.scans.append(threading.current_thread().name)
            if not self.scanning.is_set():
                self.scanning.set()
                self.release.wait(WAIT_S)
            return entries

        patcher = unittest.mock.patch.object(ringer, "scan_run_states", held)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.shut_down)

    def shut_down(self) -> None:
        self.release.set()
        for writer in self.writers:
            writer._stop.set()
            for thread in (writer._thread, writer._index_thread):
                if thread:
                    thread.join(WAIT_S)

    def writer(self, run_id: str = "mine") -> ringer.StateWriter:
        writer = ringer.StateWriter(
            run_id,
            run_id,
            "test-agent",
            self.state,
            {},
            datetime.now(timezone.utc),
            [self.runtime],
            threading.RLock(),
            artifact=ringer.ArtifactConfig(
                enabled=True,
                out_template=str(self.state / "artifacts" / "{run_id}.html"),
                report_template=str(self.state / "artifacts" / "{run_id}-report.html"),
                index_out=self.index,
            ),
        )
        self.writers.append(writer)
        return writer

    def in_thread(self, call) -> threading.Thread:
        thread = threading.Thread(target=call, daemon=True)
        thread.start()
        self.addCleanup(thread.join, WAIT_S)
        self.addCleanup(self.release.set)
        return thread

    def started(self, run_id: str = "mine") -> ringer.StateWriter:
        writer = self.writer(run_id)
        thread = self.in_thread(writer.start)
        thread.join(5)
        self.assertFalse(thread.is_alive(), "start() waited for the index scan")
        self.assertTrue(self.scanning.wait(WAIT_S), "no index scan began")
        return writer

    def index_done(self, writer: ringer.StateWriter) -> None:
        self.release.set()
        writer._index_thread.join(WAIT_S)

    def wait_for_state(self, writer: ringer.StateWriter, key: str, value: object) -> None:
        deadline = time.monotonic() + WAIT_S
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError, json.JSONDecodeError):
                if json.loads(writer.path.read_text(encoding="utf-8")).get(key) == value:
                    return
            time.sleep(0.05)
        self.fail(f"the state file never said {key}={value!r}")

    def test_the_state_file_keeps_updating_while_the_index_is_scanned(self) -> None:
        writer = self.started()
        self.wait_for_state(writer, "tokens", 0)
        for tokens in (7, 9):  # two later writes, by the writer's own loop
            self.runtime.tokens = tokens
            self.wait_for_state(writer, "tokens", tokens)
        port = self.in_thread(lambda: writer.set_port(1234))
        port.join(5)
        self.assertFalse(port.is_alive(), "set_port() waited for the index scan")
        self.assertEqual(1, len(self.scans))

    def test_the_index_is_refreshed_only_every_few_seconds(self) -> None:
        writer = self.started()
        self.index_done(writer)
        first = writer._index_thread
        for _ in range(5):
            writer.flush()
        self.assertIs(first, writer._index_thread)
        writer._index_due = 0.0  # the interval has passed
        writer.flush()
        writer._index_thread.join(WAIT_S)
        self.assertEqual(2, len(self.scans))

    def test_two_writers_never_scan_at_once(self) -> None:
        self.started()
        other = self.writer("other")
        other.flush()
        other._index_thread.join(0.5)
        self.assertEqual(1, len(self.scans))
        self.release.set()
        other._index_thread.join(WAIT_S)
        self.assertEqual(2, len(self.scans))

    def test_finish_waits_and_an_older_scan_cannot_overwrite_the_final_index(self) -> None:
        writer = self.started()  # holds entries that say the run is live
        older = writer._index_thread
        self.runtime.status = "pass"

        def end() -> None:
            writer.finish()
            writer.stop()

        ending = self.in_thread(end)
        ending.join(2)
        self.release.set()
        ending.join(WAIT_S)
        older.join(WAIT_S)
        self.assertFalse(ending.is_alive(), "finish() deadlocked")
        html = self.index.read_text(encoding="utf-8")
        self.assertIn(">finished</span>", html)
        self.assertIn("1 pass / 0 fail", html)
        self.assertIn(">report</a>", html)

    def test_the_final_index_is_written_once_by_stop(self) -> None:
        writer = self.started()
        self.index_done(writer)
        self.runtime.status = "pass"
        with self.index_writes() as writes:
            writer.finish()
            self.assertEqual([], writes, "finish() wrote the index before the writer thread ended")
            writer.stop()
        self.assertEqual(1, len(writes))
        self.assertIn(">finished</span>", writes[0])

    def test_a_late_write_by_the_writer_thread_does_not_undo_the_final_state(self) -> None:
        writer = self.started()
        self.index_done(writer)
        replace = ringer._replace_with_retry
        held, release, landed = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow_replace(src: Path, dst: Path) -> None:
            late = threading.current_thread() is writer._thread and dst == writer.path
            if not late or held.is_set():
                return replace(src, dst)
            held.set()
            release.wait(3)  # longer than stop() waits for the thread
            replace(src, dst)
            landed.set()

        scan = ringer.scan_run_states

        def final_scan(state_dir: Path):
            release.set()  # a write still held lands just before the index reads
            landed.wait(WAIT_S)
            return scan(state_dir)

        with unittest.mock.patch.object(ringer, "_replace_with_retry", slow_replace):
            self.assertTrue(held.wait(WAIT_S))  # holding a "live" snapshot
            self.runtime.status = "pass"
            with unittest.mock.patch.object(ringer, "scan_run_states", final_scan):
                writer.finish()
                writer.stop()
            writer._thread.join(WAIT_S)
        self.assertEqual("finished", json.loads(writer.path.read_text(encoding="utf-8"))["state"])
        html = self.index.read_text(encoding="utf-8")
        self.assertIn(">finished</span>", html)
        self.assertIn(">report</a>", html)

    def test_every_write_of_the_state_file_is_in_turn(self) -> None:
        write, unguarded = ringer.atomic_write_json, []
        writer = self.writer()

        def checking(path: Path, data: object) -> None:
            if path == writer.path and not writer._write_lock.locked():
                unguarded.append(data)
            write(path, data)

        with unittest.mock.patch.object(ringer, "atomic_write_json", checking):
            writer.start()
            self.release.set()
            writer.finish()
            writer.stop()
        self.assertEqual([], unguarded)

    @contextlib.contextmanager
    def index_writes(self, between=None):
        """The index pages written; between(n) runs after the nth scan, before its write."""
        write, writes = ringer.atomic_write_text, []

        def recording(path: Path, text: str) -> None:
            if path == self.index:
                writes.append(text)
                if between:
                    between(len(writes))
            write(path, text)

        with unittest.mock.patch.object(ringer, "atomic_write_text", recording):
            yield writes

    def ended(self, between) -> list[str]:
        """Stop a writer while other runs change under its final index."""
        writer = self.started()
        self.index_done(writer)
        with self.index_writes(between) as writes:
            writer.stop()
        return writes

    def test_another_run_ending_under_the_final_write_is_written_again(self) -> None:
        self.record("other")  # finished, its report not yet written
        report = str(self.state / "other-report.html")

        def other_ends(write: int) -> None:
            if write == 1:
                self.record("other", report_ready=True, report_path=report)

        writes = self.ended(other_ends)
        self.assertEqual(2, len(writes))
        self.assertNotIn("other-report.html", writes[0])
        self.assertIn("other-report.html", self.index.read_text(encoding="utf-8"))

    def test_a_run_added_or_removed_under_the_final_write_is_written_again(self) -> None:
        def another_appears(write: int) -> None:
            if write == 1:
                self.record("newcomer", state="live", finished=False)
            elif write == 2:
                (self.state / "runs" / "newcomer.json").unlink()

        self.assertEqual(3, len(self.ended(another_appears)))

    def test_a_live_run_that_only_progresses_is_not_written_again(self) -> None:
        self.record("other", state="live", finished=False, elapsed_s=1)

        def other_progresses(write: int) -> None:
            self.record("other", state="live", finished=False, elapsed_s=60 + write)

        self.assertEqual(1, len(self.ended(other_progresses)))

    def test_the_final_index_gives_up_after_three_writes(self) -> None:
        def always_another(write: int) -> None:
            if write < 10:
                self.record(f"newcomer{write}")

        self.assertEqual(3, len(self.ended(always_another)))

    @contextlib.contextmanager
    def held_file(self, held: Path, failures: int):
        """The next replaces of one file fail, as they do while a reader holds it."""
        replace, tried = ringer._replace_with_retry, []

        def refusing(src: Path, dst: Path) -> None:
            if dst == held:
                tried.append(src)
                if len(tried) <= failures:
                    raise PermissionError("held open by a reader")
            replace(src, dst)

        with unittest.mock.patch.object(ringer, "_replace_with_retry", refusing):
            yield tried

    def finished_writer(self) -> ringer.StateWriter:
        writer = self.started()  # the index says the run is live
        self.index_done(writer)
        self.runtime.status = "pass"
        writer.finish()
        return writer

    def test_a_failed_final_index_write_is_tried_again(self) -> None:
        writer = self.finished_writer()
        with self.held_file(self.index, 2) as tried:
            writer.stop()
        self.assertEqual(3, len(tried))
        self.assertIn(">finished</span>", self.index.read_text(encoding="utf-8"))

    def test_an_index_that_stays_held_is_given_up_on_and_is_not_fatal(self) -> None:
        writer = self.finished_writer()
        with self.held_file(self.index, 99) as tried:
            writer.stop()
        self.assertEqual(3, len(tried))

    def test_a_failed_rewrite_is_tried_again(self) -> None:
        writer = self.finished_writer()
        replace, tried = ringer._replace_with_retry, []

        def second_refused(src: Path, dst: Path) -> None:
            if dst == self.index:
                tried.append(src)
                if len(tried) == 1:
                    self.record("newcomer")  # so the page must be written again
                elif len(tried) == 2:
                    raise PermissionError("held open by a reader")
            replace(src, dst)

        with unittest.mock.patch.object(ringer, "_replace_with_retry", second_refused):
            writer.stop()
        self.assertEqual(3, len(tried))
        self.assertIn(">newcomer</td>", self.index.read_text(encoding="utf-8"))

    def test_a_failed_final_scan_is_tried_again(self) -> None:
        writer = self.finished_writer()
        scan, calls = ringer.scan_run_states, []

        def failing_once(state_dir: Path):
            calls.append(state_dir)
            if len(calls) == 1:
                raise OSError("no listing just now")
            return scan(state_dir)

        with unittest.mock.patch.object(ringer, "scan_run_states", failing_once):
            writer.stop()
        self.assertIn(">finished</span>", self.index.read_text(encoding="utf-8"))

    def test_a_failed_last_state_write_still_writes_the_final_index(self) -> None:
        writer = self.finished_writer()
        with self.held_file(writer.path, 99):
            with self.assertRaises(PermissionError):
                writer.stop()
        state = json.loads(writer.path.read_text(encoding="utf-8"))
        self.assertEqual(("finished", True), (state["state"], state["report_ready"]))
        self.assertIn(">finished</span>", self.index.read_text(encoding="utf-8"))
        self.assertFalse(writer._write_lock.locked())

    def test_a_snapshot_taken_late_does_not_undo_the_final_state(self) -> None:
        writer = self.started()
        self.index_done(writer)
        snapshot = writer.snapshot
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow_snapshot() -> dict[str, object]:
            state = snapshot()
            if threading.current_thread() is writer._thread and not held.is_set():
                held.set()
                release.wait(WAIT_S)
            return state

        def end() -> None:
            writer.finish()
            writer.stop()

        with unittest.mock.patch.object(writer, "snapshot", slow_snapshot):
            self.assertTrue(held.wait(WAIT_S))  # holding what says "live"
            self.runtime.status = "pass"
            # As if the two seconds stop() gives the thread had already passed.
            with unittest.mock.patch.object(writer._thread, "join"):
                ending = self.in_thread(end)
                ending.join(1)
                release.set()
                ending.join(WAIT_S)
            writer._thread.join(WAIT_S)
        self.assertEqual("finished", json.loads(writer.path.read_text(encoding="utf-8"))["state"])

    def interrupted_waits(self, writer: ringer.StateWriter, holder: object, name: str, call) -> None:
        """call() waits for the lock holder.name in waits that Ctrl+C can end."""
        tries: list[bool] = []  # whether each try would have blocked

        class Busy:
            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                tries.append(blocking)
                if len(tries) == 3:
                    raise KeyboardInterrupt  # as Ctrl+C does between two waits
                return False

            def __enter__(self) -> None:
                raise AssertionError("waited with no time limit")

            def __exit__(self, *_exc: object) -> None:
                pass

        with unittest.mock.patch.object(holder, name, Busy()):
            with self.assertRaises(KeyboardInterrupt):
                call()
        self.assertEqual([False] * 3, tries)

    def test_ctrl_c_in_the_turn_that_gets_the_lock_leaves_it_free(self) -> None:
        lock, other = threading.Lock(), threading.Event()
        lock.acquire()  # another holder, who lets go during our first wait

        def let_go_then_interrupt(*_args: object) -> None:
            if not other.is_set():
                other.set()
                lock.release()
            raise KeyboardInterrupt

        class AsOnWindows:
            """Ctrl+C during a blocking acquire is raised once it returns, lock and all."""

            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                if not blocking:
                    return lock.acquire(blocking=False)
                other.set()
                lock.release()
                lock.acquire()
                raise KeyboardInterrupt

            def release(self) -> None:
                lock.release()

        with unittest.mock.patch.object(ringer.time, "sleep", let_go_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                with ringer.interruptible(AsOnWindows()):
                    self.fail("the interrupt was lost")
        self.assertFalse(lock.locked())

    def test_waiting_for_another_index_scan_can_be_interrupted(self) -> None:
        writer = self.writer()
        self.interrupted_waits(writer, ringer, "_INDEX_LOCK", writer._write_final_index)

    def test_waiting_to_write_the_state_file_can_be_interrupted(self) -> None:
        writer = self.writer()
        for name, call in (
            ("flush", writer.flush),
            ("report", lambda: writer._write_final_report_safe(writer.snapshot())),
        ):
            with self.subTest(name):
                self.interrupted_waits(writer, writer, "_write_lock", call)

    def test_an_ending_run_leaves_a_waiting_background_refresh_unwritten(self) -> None:
        for name, end in (("finished", lambda w: setattr(w, "finished", True)), ("stopping", lambda w: w._stop.set())):
            with self.subTest(name):
                writer = self.writer(name)
                end(writer)
                with unittest.mock.patch.object(writer, "_write_index_safe") as write:
                    writer._index_once()
                write.assert_not_called()

    def test_stop_alone_leaves_the_last_state_in_the_index(self) -> None:
        writer = self.started()
        self.index_done(writer)
        self.runtime.status = "pass"
        writer.stop()
        self.assertIn("1 pass / 0 fail", self.index.read_text(encoding="utf-8"))

    def pause_after_a_refresh_costing(self, cpu_s: float) -> tuple[float, float]:
        """The shortest and longest the wait set by a refresh can have been."""
        writer = self.writer()
        with unittest.mock.patch.object(writer, "_write_index_safe"), unittest.mock.patch.object(
            ringer.time, "thread_time", side_effect=[100.0, 100.0 + cpu_s]
        ):
            before = time.monotonic()
            writer._index_once()
            after = time.monotonic()
        return writer._index_due - after, writer._index_due - before

    def test_a_costly_refresh_is_followed_by_a_long_pause(self) -> None:
        low, high = self.pause_after_a_refresh_costing(2.0)
        self.assertLessEqual(low, 18.0 + 1e-6)  # nine times its cost: a tenth of a core
        self.assertGreaterEqual(high, 18.0 - 1e-6)

    def test_a_cheap_refresh_still_waits_the_usual_interval(self) -> None:
        low, high = self.pause_after_a_refresh_costing(0.1)
        self.assertLessEqual(low, ringer.INDEX_REFRESH_S + 1e-6)
        self.assertGreaterEqual(high, ringer.INDEX_REFRESH_S - 1e-6)

    def test_an_index_failure_is_not_fatal(self) -> None:
        def broken(_state_dir: Path):
            raise OSError("no index today")

        with unittest.mock.patch.object(ringer, "scan_run_states", broken):
            writer = self.writer()
            writer.start()
            writer._index_thread.join(WAIT_S)
            writer.finish()
            writer.stop()
        self.assertEqual("finished", json.loads(writer.path.read_text(encoding="utf-8"))["state"])


if __name__ == "__main__":
    unittest.main()
