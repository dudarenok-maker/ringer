#!/usr/bin/env python3
"""Concurrent Ringer runs share library.json / index.html / live pages.

Regression: on Windows, os.replace onto a file another process has open fails
with PermissionError ([WinError 5] ACCESS_DENIED). The write was logged
"non-fatal" and dropped, leaving the library and status pages stale. The
replace is now retried with a bounded backoff, and library.json's
read-modify-write is serialised under a cross-process lock file.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ringer  # noqa: E402
from ringer import (  # noqa: E402
    append_artifact_library_version,
    atomic_write_text,
    reconcile_artifact_library_dead_runs,
    write_artifact_library,
    read_artifact_library,
    update_artifact_library_live,
)


class ReplaceRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        patcher = mock.patch.object(ringer.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_replace_retried_after_permission_error(self) -> None:
        target = self.root / "library.json"
        real_replace = ringer.os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "[WinError 5] Access is denied")
            return real_replace(src, dst)

        with mock.patch.object(ringer.os, "replace", side_effect=flaky):
            atomic_write_text(target, "hello")

        self.assertEqual(calls["n"], 3)
        self.assertEqual(target.read_text(encoding="utf-8"), "hello")
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_replace_reraises_after_bounded_attempts(self) -> None:
        target = self.root / "library.json"
        with mock.patch.object(
            ringer.os, "replace", side_effect=PermissionError(13, "denied")
        ) as replace:
            with self.assertRaises(PermissionError):
                atomic_write_text(target, "hello")

        self.assertEqual(replace.call_count, len(ringer._REPLACE_RETRY_DELAYS) + 1)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_lock_acquire_retries_permission_error_on_windows(self) -> None:
        """Windows O_CREAT|O_EXCL under contention can raise PermissionError
        (errno 13) instead of FileExistsError; the lock must still be taken.

        Goes through _artifact_library_lock (the path the library writes take)
        and builds the lock Path before faking os.name: pathlib reads os.name at call time, so constructing a Path
        under the fake would yield a WindowsPath and mangle POSIX paths."""
        real_open = ringer.os.open
        calls = {"n": 0}
        lock_path = ringer.artifact_library_path(self.root).with_name("library.json.lock")

        def flaky(path, flags, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError(13, "Permission denied")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ringer.os, "name", "nt"), mock.patch.object(
            ringer.os, "open", side_effect=flaky
        ):
            with ringer._artifact_library_lock(self.root):
                held = lock_path.exists()

        self.assertIs(type(lock_path), type(Path()))
        self.assertGreaterEqual(calls["n"], 2)
        self.assertTrue(held)
        self.assertFalse(lock_path.exists())

    def test_lock_acquire_permission_error_raises_on_posix(self) -> None:
        """On POSIX a PermissionError is a genuinely unwritable dir: no spin."""
        with mock.patch.object(ringer.os, "name", "posix"), mock.patch.object(
            ringer.os, "open", side_effect=PermissionError(13, "Permission denied")
        ):
            with self.assertRaises(PermissionError):
                with ringer._exclusive_lock(self.root / "x.lock", 5.0, 30.0):
                    pass

    def test_interleaved_library_updates_both_survive(self) -> None:
        """Two runs updating different entries must not drop each other's.

        Each writer is forced to pause between its read and its write by
        wrapping read_artifact_library; without the lock both read the empty
        library and the second write clobbers the first.
        """
        real_read = ringer.read_artifact_library
        both_read = threading.Barrier(2, timeout=0.5)

        def slow_read(state_dir):
            data = real_read(state_dir)
            try:
                both_read.wait()
            except threading.BrokenBarrierError:
                pass  # the lock serialised us: the other writer cannot arrive
            return data

        def worker(name: str) -> None:
            update_artifact_library_live(
                self.root, run_name=name, run_id=f"id-{name}", identity="t", state="live"
            )

        with mock.patch.object(ringer, "read_artifact_library", side_effect=slow_read):
            threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(sorted(read_artifact_library(self.root)["artifacts"]), ["a", "b"])


# Child process: runs one library writer and pauses between its read and its
# write (after signalling `marker`) until `release` exists.
_CHILD = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import ringer
state, op, marker, release = Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
real = ringer.read_artifact_library
def slow(sd):
    data = real(sd)
    Path(marker).write_text("x")
    end = time.time() + 15
    while not os.path.exists(release) and time.time() < end:
        time.sleep(0.02)
    return data
ringer.read_artifact_library = slow
if op == "update":
    ringer.update_artifact_library_live(state, run_name="c", run_id="id-c", identity="t", state="live")
elif op == "append":
    ringer.append_artifact_library_version(
        state, run_name="c", run_id="id-c", identity="t", outcome="pass",
        version_path=state / "v.html", report_path=None, tasks_pass=1, tasks_fail=0)
else:
    ringer.reconcile_artifact_library_dead_runs(state)
"""


class CrossProcessLibraryLockTests(unittest.TestCase):
    """A writer in ANOTHER process, paused mid read-modify-write, must make a
    second writer wait. An in-process lock (or a missing one) lets the
    second write land first and the paused writer's stale copy clobber it."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.home = self.root / "home"
        env = mock.patch.dict(os.environ, {"RINGER_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        # a seed entry that reconcile will flip to "died" (its run is not active)
        write_artifact_library(
            self.root,
            {"artifacts": {"seed": {"state": "live", "current_run_id": "id-seed", "versions": []}}},
        )

    def _run_pair(self, child_op: str, parent_op) -> dict:
        marker, release = self.root / "marker", self.root / "release"
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", _CHILD, str(Path(ringer.__file__).parent),
             str(self.root), child_op, str(marker), str(release)],
            env=dict(os.environ),
        )
        self.addCleanup(child.kill)
        pause = threading.Event()
        for _ in range(300):
            if marker.exists():
                break
            pause.wait(0.05)
        self.assertTrue(marker.exists(), "child never reached its read")
        parent = threading.Thread(target=parent_op)
        parent.start()
        pause.wait(0.5)  # unlocked: the parent writes now; locked: it is blocked
        release.write_text("x")
        parent.join(timeout=20)
        self.assertEqual(child.wait(timeout=20), 0)
        return read_artifact_library(self.root)["artifacts"]

    def _update_p(self) -> None:
        update_artifact_library_live(self.root, run_name="p", run_id="id-p", identity="t", state="live")

    def test_append_then_update(self) -> None:
        arts = self._run_pair("append", self._update_p)
        self.assertIn("c", arts)
        self.assertIn("p", arts)

    def test_update_then_append(self) -> None:
        def parent() -> None:
            append_artifact_library_version(
                self.root, run_name="p", run_id="id-p", identity="t", outcome="pass",
                version_path=self.root / "p.html", report_path=None, tasks_pass=1, tasks_fail=0,
            )

        arts = self._run_pair("update", parent)
        self.assertIn("c", arts)
        self.assertIn("p", arts)

    def test_reconcile_then_update(self) -> None:
        arts = self._run_pair("reconcile", self._update_p)
        self.assertEqual(arts["seed"]["state"], "died")
        self.assertIn("p", arts)

    def test_update_then_reconcile(self) -> None:
        arts = self._run_pair("update", lambda: reconcile_artifact_library_dead_runs(self.root))
        self.assertEqual(arts["seed"]["state"], "died")
        self.assertIn("c", arts)


if __name__ == "__main__":
    unittest.main()
