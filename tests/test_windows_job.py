#!/usr/bin/env python3
"""Windows Job Object containment for checks and workers.

The real-process tests run on win32 only; the fake-based ones run everywhere.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ringer_module_job", ROOT / "ringer.py")
assert SPEC is not None and SPEC.loader is not None
ringer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ringer
SPEC.loader.exec_module(ringer)

WIN32 = sys.platform == "win32"

# A shell command whose root process exits at once but leaves a long-lived
# grandchild behind, recording the grandchild's pid in a file. The pause keeps
# the spawn after the job assignment, which is the contract under test: a child
# started before assignment escapes by design.
LAUNCHER = (
    "import subprocess, sys, time; time.sleep(0.5); "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
    "open(sys.argv[1], 'w').write(str(p.pid))"
)


def pid_alive(pid: int) -> bool:
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_uint32()
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def force_kill(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)


async def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


class FakeKernel32:
    def __init__(self, terminate_ok: bool = True, order: list[str] | None = None) -> None:
        self.terminate_ok = terminate_ok
        self.order = order
        self.terminated: list[int] = []
        self.closed: list[int] = []

    def TerminateJobObject(self, handle: int, code: int) -> int:
        if self.order is not None:
            self.order.append("job")
        self.terminated.append(handle)
        return 1 if self.terminate_ok else 0

    def CloseHandle(self, handle: int) -> int:
        self.closed.append(handle)
        return 1


class FakeProc:
    pid = 4242
    returncode = 0


class JobHelperTests(unittest.TestCase):
    def test_close_is_idempotent_and_disarms_terminate(self) -> None:
        k32 = FakeKernel32()
        job = ringer.WindowsJob(77, k32)
        self.assertTrue(job.terminate())
        job.close()
        job.close()
        self.assertEqual([77], k32.closed)
        self.assertFalse(job.terminate())
        self.assertEqual([77], k32.terminated)

    def test_job_terminates_before_taskkill_even_when_root_exited(self) -> None:
        proc = FakeProc()
        proc._ringer_job = ringer.WindowsJob(5, FakeKernel32())
        taskkill = unittest.mock.AsyncMock(return_value=True)
        with unittest.mock.patch.object(ringer.os, "name", "nt"), \
                unittest.mock.patch.object(ringer, "kill_windows_process_tree", taskkill):
            asyncio.run(ringer.terminate_process_group(proc))
            asyncio.run(ringer.kill_process_group(proc))
        taskkill.assert_not_called()

    def test_live_root_runs_taskkill_then_the_job(self) -> None:
        proc = FakeProc()
        proc.returncode = None
        order: list[str] = []
        k32 = FakeKernel32(order=order)
        proc._ringer_job = ringer.WindowsJob(5, k32)
        taskkill = unittest.mock.AsyncMock(return_value=True, side_effect=lambda *a, **k: order.append("taskkill") or True)
        with unittest.mock.patch.object(ringer.os, "name", "nt"), \
                unittest.mock.patch.object(ringer, "kill_windows_process_tree", taskkill):
            asyncio.run(ringer.terminate_process_group(proc))
        taskkill.assert_awaited_once()
        self.assertEqual([5], k32.terminated)
        self.assertEqual(["taskkill", "job"], order)

    def test_failed_job_terminate_falls_back_to_taskkill(self) -> None:
        proc = FakeProc()
        proc.returncode = None
        proc._ringer_job = ringer.WindowsJob(5, FakeKernel32(terminate_ok=False))
        taskkill = unittest.mock.AsyncMock(return_value=True)
        with unittest.mock.patch.object(ringer.os, "name", "nt"), \
                unittest.mock.patch.object(ringer, "kill_windows_process_tree", taskkill):
            asyncio.run(ringer.terminate_process_group(proc))
        taskkill.assert_awaited_once()

    def test_no_job_uses_taskkill_only(self) -> None:
        taskkill = unittest.mock.AsyncMock(return_value=True)
        with unittest.mock.patch.object(ringer.os, "name", "nt"), \
                unittest.mock.patch.object(ringer, "kill_windows_process_tree", taskkill):
            proc = FakeProc()
            proc.returncode = None
            asyncio.run(ringer.kill_process_group(proc))
        taskkill.assert_awaited_once()

    def test_attach_is_a_noop_off_windows(self) -> None:
        proc = FakeProc()
        with unittest.mock.patch.object(ringer.os, "name", "posix"), \
                unittest.mock.patch.object(ringer, "create_windows_job") as create:
            ringer.attach_windows_job(proc)
        create.assert_not_called()
        self.assertFalse(hasattr(proc, "_ringer_job"))


@unittest.skipUnless(WIN32, "Job Objects are Windows-only")
class WindowsJobProcessTests(unittest.IsolatedAsyncioTestCase):
    def test_extended_limit_struct_has_the_win32_layout(self) -> None:
        import ctypes

        k32 = ringer._windows_kernel32()
        expected = 144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112
        self.assertEqual(expected, ctypes.sizeof(k32.ExtendedLimit))

    async def spawn_orphaning_check(self, pidfile: Path) -> asyncio.subprocess.Process:
        # Exec the launcher directly: it is then the job's root, so its own sleep
        # really does keep the grandchild spawn after the assignment (behind cmd.exe
        # the launcher would be a first child that can itself escape the job).
        ringer.prepare_windows_job()
        return await asyncio.create_subprocess_exec(
            sys.executable, "-c", LAUNCHER, str(pidfile),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )

    async def test_kill_reaches_a_grandchild_whose_parent_already_exited(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "grandchild.pid"
            proc = await self.spawn_orphaning_check(pidfile)
            ringer.attach_windows_job(proc)
            grandchild = 0
            try:
                await asyncio.wait_for(proc.wait(), timeout=20)
                self.assertTrue(
                    await wait_until(lambda: pidfile.exists() and pidfile.read_text().strip() != ""),
                    "the launcher never recorded the grandchild pid",
                )
                grandchild = int(pidfile.read_text())
                self.assertTrue(pid_alive(grandchild), "the grandchild should outlive its parent")
                await ringer.terminate_process_group(proc)
                self.assertTrue(
                    await wait_until(lambda: not pid_alive(grandchild)),
                    f"grandchild {grandchild} survived the kill of its exited parent",
                )
            finally:
                ringer.release_windows_job(proc)
                if grandchild and pid_alive(grandchild):
                    force_kill(grandchild)

    async def test_kill_reaches_a_child_that_escaped_the_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            child_code = (
                "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
            )
            ringer.prepare_windows_job()
            proc = await asyncio.create_subprocess_shell(
                f'"{sys.executable}" -c "{child_code}" "{pidfile}"',
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            child = 0
            try:
                # The child exists before the job does, so it is not in the job.
                self.assertTrue(
                    await wait_until(lambda: pidfile.exists() and pidfile.read_text().strip() != ""),
                    "the child never recorded its pid",
                )
                child = int(pidfile.read_text())
                ringer.attach_windows_job(proc)
                await ringer.terminate_process_group(proc)
                self.assertTrue(
                    await wait_until(lambda: not pid_alive(child)),
                    f"child {child} that escaped the job survived the kill",
                )
            finally:
                ringer.release_windows_job(proc)
                if child and pid_alive(child):
                    force_kill(child)

    async def test_hud_started_inside_a_job_survives_the_job_release(self) -> None:
        import socket
        import types

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmpdir = Path(tmp)
            go, pidfile = tmpdir / "go", tmpdir / "hud.pid"
            fake_hud = tmpdir / "fake_hud.py"
            fake_hud.write_text(
                "import os, time\n"
                "open(os.environ['HUD_PID_FILE'], 'w').write(str(os.getpid()))\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            # A ringer process running inside a worker's job: it starts the HUD the
            # way `ringer.py ask` does, with the real ensure_hud_running.
            parent = tmpdir / "parent.py"
            parent.write_text(
                "import importlib.util, os, sys, time, types\n"
                "from pathlib import Path\n"
                f"spec = importlib.util.spec_from_file_location('r', {str(ROOT / 'ringer.py')!r})\n"
                "r = importlib.util.module_from_spec(spec); sys.modules['r'] = r; spec.loader.exec_module(r)\n"
                f"go = Path({str(go)!r})\n"
                "while not go.exists(): time.sleep(0.05)\n"
                f"r.__file__ = {str(fake_hud)!r}\n"
                f"r.ensure_hud_running(types.SimpleNamespace(hud_port={{PORT}}, state_dir=Path({str(tmpdir)!r})), open_browser=False)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            parent.write_text(parent.read_text(encoding="utf-8").replace("{PORT}", str(port)), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "RINGER_NO_HUD"}
            env["HUD_PID_FILE"] = str(pidfile)
            ringer.prepare_windows_job()
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(parent),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            hud = 0
            try:
                ringer.attach_windows_job(proc)
                go.write_text("go")
                self.assertTrue(
                    await wait_until(lambda: pidfile.exists() and pidfile.read_text().strip() != "", 20),
                    "the HUD stand-in never started",
                )
                hud = int(pidfile.read_text())
                ringer.release_windows_job(proc)
                await asyncio.wait_for(proc.wait(), timeout=10)
                await asyncio.sleep(1)
                self.assertTrue(pid_alive(hud), f"HUD {hud} was killed with the worker's job")
            finally:
                ringer.release_windows_job(proc)
                if hud and pid_alive(hud):
                    force_kill(hud)

    async def test_hud_starts_inside_a_job_that_forbids_breakaway(self) -> None:
        import socket

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmpdir = Path(tmp)
            go, pidfile = tmpdir / "go", tmpdir / "hud.pid"
            fake_hud = tmpdir / "fake_hud.py"
            fake_hud.write_text(
                "import os, time\n"
                "open(os.environ['HUD_PID_FILE'], 'w').write(str(os.getpid()))\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            parent = tmpdir / "parent.py"
            parent.write_text(
                "import importlib.util, os, sys, time, types\n"
                "from pathlib import Path\n"
                f"spec = importlib.util.spec_from_file_location('r', {str(ROOT / 'ringer.py')!r})\n"
                "r = importlib.util.module_from_spec(spec); sys.modules['r'] = r; spec.loader.exec_module(r)\n"
                f"go = Path({str(go)!r})\n"
                "while not go.exists(): time.sleep(0.05)\n"
                f"r.__file__ = {str(fake_hud)!r}\n"
                f"r.ensure_hud_running(types.SimpleNamespace(hud_port={port}, state_dir=Path({str(tmpdir)!r})), open_browser=False)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k != "RINGER_NO_HUD"}
            env["HUD_PID_FILE"] = str(pidfile)
            ringer.prepare_windows_job()
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(parent),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            hud = 0
            try:
                # An outer job that forbids breakaway: CREATE_BREAKAWAY_FROM_JOB is refused,
                # so ensure_hud_running must retry without the flag.
                with unittest.mock.patch.object(ringer, "_JOB_OBJECT_LIMIT_BREAKAWAY_OK", 0):
                    ringer.attach_windows_job(proc)
                go.write_text("go")
                self.assertTrue(
                    await wait_until(lambda: pidfile.exists() and pidfile.read_text().strip() != "", 20),
                    "the HUD never started inside a job that forbids breakaway",
                )
                hud = int(pidfile.read_text())
            finally:
                ringer.release_windows_job(proc)
                if hud and pid_alive(hud):
                    force_kill(hud)
                # Both hold files in tmpdir (hud.log); let them go before it is removed.
                await asyncio.wait_for(proc.wait(), timeout=10)
                if hud:
                    await wait_until(lambda: not pid_alive(hud), 10)

    async def test_failed_assignment_fails_open_to_taskkill(self) -> None:
        k32 = ringer._windows_kernel32()
        real_taskkill = ringer.kill_windows_process_tree
        killed = []

        async def spy(proc: asyncio.subprocess.Process) -> bool:
            killed.append(proc.pid)
            return await real_taskkill(proc)

        sleeper = f'"{sys.executable}" -c "import time; time.sleep(60)"'
        with unittest.mock.patch.object(k32, "AssignProcessToJobObject", return_value=0), \
                unittest.mock.patch.object(ringer, "kill_windows_process_tree", spy), \
                unittest.mock.patch.object(ringer, "CHECK_TIMEOUT_S", 1):
            rc, timed_out, output = await asyncio.wait_for(
                ringer.Verifier._run_check(sleeper, Path.cwd()), timeout=60
            )
        self.assertTrue(timed_out)
        self.assertTrue(killed, "the taskkill fallback was not used")
        # A failing assignment must not make a normal check fail either.
        with unittest.mock.patch.object(k32, "AssignProcessToJobObject", return_value=0):
            rc, timed_out, output = await ringer.Verifier._run_check(
                f'"{sys.executable}" -c "print(123)"', Path.cwd()
            )
        self.assertEqual((0, False), (rc, timed_out))
        self.assertIn("123", output)

    async def test_job_handle_is_closed_after_a_normal_run_and_after_a_timeout(self) -> None:
        jobs: list[object] = []
        real_create = ringer.create_windows_job

        def recording_create(pid: int):
            job = real_create(pid)
            jobs.append(job)
            return job

        with unittest.mock.patch.object(ringer, "create_windows_job", recording_create):
            await ringer.Verifier._run_check(f'"{sys.executable}" -c "print(1)"', Path.cwd())
            with unittest.mock.patch.object(ringer, "CHECK_TIMEOUT_S", 1):
                _rc, timed_out, _out = await ringer.Verifier._run_check(
                    f'"{sys.executable}" -c "import time; time.sleep(60)"', Path.cwd()
                )
        self.assertTrue(timed_out)
        self.assertEqual(2, len(jobs))
        for job in jobs:
            self.assertIsNotNone(job, "job creation failed")
            self.assertIsNone(job._handle, "job handle leaked")

    async def test_closing_the_job_kills_stragglers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "grandchild.pid"
            proc = await self.spawn_orphaning_check(pidfile)
            ringer.attach_windows_job(proc)
            grandchild = 0
            try:
                await asyncio.wait_for(proc.wait(), timeout=20)
                self.assertTrue(await wait_until(lambda: pidfile.exists() and pidfile.read_text().strip() != ""))
                grandchild = int(pidfile.read_text())
                ringer.release_windows_job(proc)
                self.assertTrue(await wait_until(lambda: not pid_alive(grandchild)))
            finally:
                if grandchild and pid_alive(grandchild):
                    force_kill(grandchild)


if __name__ == "__main__":
    unittest.main(verbosity=2)
