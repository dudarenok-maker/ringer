#!/usr/bin/env python3
"""The all-runs index scan must not hold up a run.

Regression: every StateWriter flush read and parsed every run file, so with
thousands of runs a new run's tasks sat "queued" until the first scan ended,
and each live run kept re-reading files that never change.
"""
from __future__ import annotations

import contextlib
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

    def test_finish_alone_leaves_the_final_state_in_the_index(self) -> None:
        writer = self.started()
        self.index_done(writer)
        self.runtime.status = "pass"
        writer.finish()
        self.assertIn(">finished</span>", self.index.read_text(encoding="utf-8"))
        scans = len(self.scans)
        writer.stop()
        self.assertEqual(scans, len(self.scans), "stop() wrote the same index again")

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
