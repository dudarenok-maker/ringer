#!/usr/bin/env python3
"""Concurrent Ringer runs share library.json / index.html / live pages.

Regression: on Windows, os.replace onto a file another process has open fails
with PermissionError ([WinError 5] ACCESS_DENIED). The write was logged
"non-fatal" and dropped, leaving the library and status pages stale. The
replace is now retried with a bounded backoff, and library.json's
read-modify-write is serialised under a cross-process lock file.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ringer  # noqa: E402
from ringer import (  # noqa: E402
    atomic_write_text,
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
        (errno 13) instead of FileExistsError; the update must still land."""
        real_open = ringer.os.open
        calls = {"n": 0}

        def flaky(path, flags, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError(13, "Permission denied")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ringer.os, "name", "nt"), mock.patch.object(
            ringer.os, "open", side_effect=flaky
        ):
            update_artifact_library_live(
                self.root, run_name="a", run_id="id-a", identity="t", state="live"
            )

        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(list(read_artifact_library(self.root)["artifacts"]), ["a"])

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


if __name__ == "__main__":
    unittest.main()
