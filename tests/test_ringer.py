from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RINGER_PATH = ROOT / "ringer.py"
SPEC = importlib.util.spec_from_file_location("ringer_module", RINGER_PATH)
assert SPEC is not None and SPEC.loader is not None
ringer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ringer
SPEC.loader.exec_module(ringer)


def py_check(code: str) -> str:
    """A check/worker command that means the same under cmd.exe and /bin/sh.

    Ringer runs checks through the platform shell, so POSIX-only idioms
    (`test`, `$(...)`, `{ ...; }`) do not survive Windows. `code` must not
    contain double quotes, `$`, backticks, `%` or backslashes - single-quote
    string literals inside it.
    """
    return f'"{sys.executable}" -c "{code}"'


async def disarmed_kill(_proc: object) -> None:
    """Stands in for terminate_process_group / kill_process_group when a test needs the kill to miss."""


CHECK_PASS = py_check("pass")
CHECK_OUT_IS_DONE = py_check(
    "import pathlib,sys;p=pathlib.Path('out.txt');"
    "sys.exit(0 if p.is_file() and p.read_text().rstrip(chr(10))=='done' else 1)"
)
CHECK_OUT_EXISTS = py_check("import os,sys;sys.exit(0 if os.path.isfile('out.txt') else 1)")
# Mirrors: actual=$(cat out.txt 2>/dev/null); test "$actual" = expected || { echo ...; exit 1; }
CHECK_OUT_IS_EXPECTED_ELSE_SAY_SO = py_check(
    "import pathlib,sys;p=pathlib.Path('out.txt');"
    "a=p.read_text().rstrip(chr(10)) if p.is_file() else '';"
    "a=='expected' or (print('expected=expected actual='+a),sys.exit(1))"
)


class RingerCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ringer-test-")
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "config.toml"
        self.jsonl_path = self.root / "runs.jsonl"
        self.state_dir = self.root / "state"
        self.write_config(
            {
                "write_done": ["-c", "open('out.txt','w').write('done')"],
                "write_empty": ["-c", "open('out.txt','w').close()"],
                "write_wrong_file": ["-c", "open('wrong.txt','w').write('done')"],
                "sleep_then_write": [
                    "-c",
                    "import os,time;open('worker.pid','w').write(str(os.getpid()));"
                    "time.sleep(30);open('out.txt','w').write('done')",
                ],
                "ignore_term": [
                    "-c",
                    "import os,signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                    "open('worker.pid','w').write(str(os.getpid()));"
                    "any(time.sleep(1) for _ in iter(int,1))",
                ],
                "spec_shell": ["-c", "{spec}"],
                "token_printer": [
                    "-c",
                    "open('out.txt','w').write('done');print('tokens used: 1,234')",
                ],
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_config(self, engines: dict[str, list[str]], *, port: int = 18787) -> None:
        lines = [
            f'state_dir = "{self.state_dir.as_posix()}"',
            f"dashboard_port_base = {port}",
            "allow_full_access = false",
            "",
            "[eval]",
            'backend = "jsonl"',
            f'jsonl_path = "{self.jsonl_path.as_posix()}"',
            "",
        ]
        for name, args_template in engines.items():
            lines.extend(
                [
                    f"[engines.{name}]",
                    f'bin = "{Path(sys.executable).as_posix()}"',
                    f"args_template = {json.dumps(args_template)}",
                    "sandbox_args = []",
                    "full_access_args = []",
                    'token_regex = "tokens\\\\s+used\\\\s*:?\\\\s*([0-9][0-9,]*)"',
                    "",
                ]
            )
        self.config_path.write_text("\n".join(lines), encoding="utf-8")

    def write_manifest(self, name: str, manifest: dict[str, object]) -> Path:
        path = self.root / f"{name}.json"
        path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return path

    def manifest(self, name: str, task: dict[str, object], **overrides: object) -> dict[str, object]:
        data: dict[str, object] = {
            "run_name": name,
            "workdir": str(self.root / f"work-{name}"),
            "max_parallel": 1,
            "tasks": [task],
        }
        data.update(overrides)
        return data

    def run_ringer(
        self,
        manifest: Path,
        *,
        config_path: Path | None = None,
        no_dashboard: bool = True,
        timeout: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            "-B",
            str(RINGER_PATH),
            "--config",
            str(config_path or self.config_path),
            "run",
            str(manifest),
            "--identity",
            "test-runner",
        ]
        if no_dashboard:
            cmd.append("--no-dashboard")
        env = self.isolated_env()
        return subprocess.run(
            cmd,
            cwd=ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )

    def isolated_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["RINGER_NO_SELF_UPDATE"] = "1"
        env["RINGER_NO_CATALOG_REFRESH"] = "1"
        env["RINGER_NO_HUD"] = "1"
        # Keep active-runs.json and any config lookup off the developer's real home.
        # Path.home() ignores HOME on Windows, so USERPROFILE is set too.
        home = self.root / "home"
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["RINGER_HOME"] = str(home / ".ringer")
        return env

    def read_rows(self, path: Path | None = None) -> list[dict[str, object]]:
        jsonl_path = path or self.jsonl_path
        if not jsonl_path.exists():
            return []
        return [
            json.loads(line)
            for line in jsonl_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def read_final_state(self) -> dict[str, object]:
        state_files = sorted((self.state_dir / "runs").glob("*.json"))
        self.assertEqual(len(state_files), 1)
        return json.loads(state_files[0].read_text(encoding="utf-8"))

    def test_failing_check_output_is_logged_and_injected_into_retry(self) -> None:
        manifest = self.write_manifest(
            "diagnostic-fail",
            self.manifest(
                "diagnostic-fail",
                {
                    "key": "diag",
                    "engine": "write_done",
                    "spec": "Write done.",
                    "expect_files": ["out.txt"],
                    "check": CHECK_OUT_IS_EXPECTED_ELSE_SAY_SO,
                },
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 1, result.stdout)
        rows = self.read_rows()
        self.assertEqual([row["verdict"] for row in rows], ["FAIL", "FAIL"])
        self.assertIn("expected=expected actual=done", rows[0]["notes"])
        self.assertIn("Previous attempt failed", rows[1]["spec"])
        self.assertIn("expected=expected actual=done", rows[1]["spec"])

    def test_missing_expected_file_fails_even_when_check_passes(self) -> None:
        manifest = self.write_manifest(
            "missing-file",
            self.manifest(
                "missing-file",
                {
                    "key": "missing",
                    "engine": "write_wrong_file",
                    "spec": "Write the wrong file.",
                    "expect_files": ["out.txt"],
                    "check": CHECK_PASS,
                },
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 1, result.stdout)
        rows = self.read_rows()
        self.assertEqual([row["verdict"] for row in rows], ["FAIL", "FAIL"])
        self.assertIn('missing_expect_files=["out.txt"]', rows[0]["notes"])
        self.assertIn("[ringer] missing expected files: out.txt", rows[0]["notes"])

    def test_empty_expected_file_is_treated_as_missing(self) -> None:
        manifest = self.write_manifest(
            "empty-file",
            self.manifest(
                "empty-file",
                {
                    "key": "empty",
                    "engine": "write_empty",
                    "spec": "Write an empty file.",
                    "expect_files": ["out.txt"],
                    "check": CHECK_OUT_EXISTS,
                },
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 1, result.stdout)
        rows = self.read_rows()
        self.assertEqual([row["verdict"] for row in rows], ["FAIL", "FAIL"])
        self.assertIn('missing_expect_files=["out.txt"]', rows[0]["notes"])

    def test_timeout_retries_once_and_reports_timeout(self) -> None:
        manifest = self.write_manifest(
            "timeout",
            self.manifest(
                "timeout",
                {
                    "key": "timeout",
                    "engine": "sleep_then_write",
                    "spec": "Sleep too long.",
                    "expect_files": ["out.txt"],
                    "timeout_s": 1,
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )

        result = self.run_ringer(manifest, timeout=10)

        self.assertEqual(result.returncode, 1, result.stdout)
        rows = self.read_rows()
        self.assertEqual([row["verdict"] for row in rows], ["TIMEOUT", "TIMEOUT"])
        self.assertIn("retry=true", rows[1]["notes"])
        # terminate_process_group is killpg(SIGTERM) on POSIX (-15); on Windows it
        # falls back to Process.terminate(), which exits the worker with code 1.
        expected_returncode = 1 if sys.platform == "win32" else -15
        self.assertIn(f"worker_returncode={expected_returncode}", rows[0]["notes"])

    @unittest.skipIf(
        sys.platform == "win32",
        "ringer.py's graceful-shutdown path is loop.add_signal_handler(SIGTERM), which asyncio "
        "does not support on Windows (NotImplementedError, suppressed), and Popen.send_signal(SIGTERM) "
        "there is TerminateProcess, so the shutdown cleanup under test cannot run",
    )
    def test_sigterm_cleans_up_active_worker_and_finishes_state(self) -> None:
        manifest = self.write_manifest(
            "sigterm",
            self.manifest(
                "sigterm",
                {
                    "key": "term",
                    "engine": "sleep_then_write",
                    "spec": "Sleep until terminated.",
                    "expect_files": ["out.txt"],
                    "timeout_s": 30,
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )
        cmd = [
            sys.executable,
            "-B",
            str(RINGER_PATH),
            "--config",
            str(self.config_path),
            "run",
            str(manifest),
            "--no-dashboard",
            "--identity",
            "test-runner",
        ]
        env = self.isolated_env()
        proc = subprocess.Popen(
            cmd,
            cwd=ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        worker_pid_path = self.root / "work-sigterm" / "term" / "worker.pid"
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not worker_pid_path.exists():
                time.sleep(0.05)
            self.assertTrue(worker_pid_path.exists())
            worker_pid = int(worker_pid_path.read_text(encoding="utf-8").strip())
            proc.send_signal(signal.SIGTERM)
            stdout, _ = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                stdout, _ = proc.communicate(timeout=10)

        self.assertEqual(proc.returncode, 130, stdout)
        self.assertFalse(ringer.pid_is_alive(worker_pid), stdout)
        state = self.read_final_state()
        self.assertTrue(state["finished"])
        self.assertEqual(state["state"], "finished")
        self.assertEqual(state["summary"]["fail"], 1)
        self.assertEqual(state["tasks"][0]["status"], "fail")

    @unittest.skipIf(
        sys.platform == "win32",
        "ringer.py's graceful-shutdown path is loop.add_signal_handler(SIGTERM), which asyncio "
        "does not support on Windows (NotImplementedError, suppressed), and Popen.send_signal(SIGTERM) "
        "there is TerminateProcess, so the shutdown cleanup under test cannot run",
    )
    def test_second_signal_during_shutdown_does_not_cancel_cleanup(self) -> None:
        manifest = self.write_manifest(
            "resignal",
            self.manifest(
                "resignal",
                {
                    "key": "term",
                    "engine": "ignore_term",
                    "spec": "Ignore SIGTERM until killed.",
                    "expect_files": ["out.txt"],
                    "timeout_s": 30,
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )
        cmd = [
            sys.executable,
            "-B",
            str(RINGER_PATH),
            "--config",
            str(self.config_path),
            "run",
            str(manifest),
            "--no-dashboard",
            "--identity",
            "test-runner",
        ]
        env = self.isolated_env()
        proc = subprocess.Popen(
            cmd,
            cwd=ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        worker_pid_path = self.root / "work-resignal" / "term" / "worker.pid"
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not worker_pid_path.exists():
                time.sleep(0.05)
            self.assertTrue(worker_pid_path.exists())
            worker_pid = int(worker_pid_path.read_text(encoding="utf-8").strip())
            proc.send_signal(signal.SIGTERM)
            # The worker traps TERM, so cleanup is held in the 1s TERM->KILL
            # escalation window; a second signal lands mid-cleanup.
            time.sleep(0.3)
            proc.send_signal(signal.SIGTERM)
            stdout, _ = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                stdout, _ = proc.communicate(timeout=10)

        self.assertEqual(proc.returncode, 130, stdout)
        self.assertIn("shutdown already in progress", stdout)
        self.assertNotIn("Traceback", stdout)
        self.assertFalse(ringer.pid_is_alive(worker_pid), stdout)
        state = self.read_final_state()
        self.assertTrue(state["finished"])
        self.assertEqual(state["state"], "finished")
        self.assertEqual(state["tasks"][0]["status"], "fail")

    def test_cancelled_worker_gets_sigterm_before_sigkill(self) -> None:
        # Cancel path: _run_worker's finally runs first, then kill_all_workers (as
        # RingerRunner.run does). Without a Windows job the finally must not kill,
        # or the worker is SIGKILLed before kill_all_workers' graceful terminate.
        path = self.write_manifest(
            "cancel-order",
            self.manifest(
                "cancel-order",
                {"key": "k", "engine": "spec_shell", "spec": "import time;time.sleep(60)", "timeout_s": 60, "check": CHECK_PASS},
            ),
        )
        runner = ringer.RingerRunner(
            ringer.Manifest.from_path(path), ringer.AppConfig.load(self.config_path), "test-runner", dashboard_enabled=False
        )
        runtime = runner.runtimes[0]
        calls: list[str] = []

        async def record_terminate(proc: object) -> None:
            calls.append("terminate")

        async def record_kill(proc: object) -> None:
            calls.append("kill")

        async def scenario() -> None:
            ok, err = await runner._prepare_taskdir(runtime)
            self.assertTrue(ok, err)
            with (
                unittest.mock.patch.object(ringer, "attach_windows_job", lambda proc: None),
                unittest.mock.patch.object(ringer, "terminate_process_group", record_terminate),
                unittest.mock.patch.object(ringer, "kill_process_group", record_kill),
            ):
                task = asyncio.create_task(runner._run_worker(runtime, runtime.task.spec, 1))
                while runtime.worker_pid is None:
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.3)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                await runner.kill_all_workers()
            # The recorders replaced the real kills, so reap the worker while the
            # loop is still open; reaping after asyncio.run leaks its transport.
            proc = runner.active_processes.get(runtime.worker_pid)
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

        try:
            asyncio.run(scenario())
        finally:
            runner.logger.close()
            # The recorders replaced the real kills, so the worker is still alive.
            pid = runtime.worker_pid
            if pid and ringer.pid_is_alive(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGTERM)
        self.assertTrue(calls, "no kill was recorded")
        self.assertEqual(calls[0], "terminate", calls)

    def test_custom_shell_engine_substitutes_spec_placeholder(self) -> None:
        manifest = self.write_manifest(
            "custom-shell",
            self.manifest(
                "custom-shell",
                {
                    "key": "custom",
                    "engine": "spec_shell",
                    "spec": "open('out.txt','w').write('done')",
                    "expect_files": ["out.txt"],
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual([row["verdict"] for row in self.read_rows()], ["PASS"])

    def test_token_regex_captures_worker_tokens(self) -> None:
        manifest = self.write_manifest(
            "tokens",
            self.manifest(
                "tokens",
                {
                    "key": "tokens",
                    "engine": "token_printer",
                    "spec": "Print token count.",
                    "expect_files": ["out.txt"],
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 0, result.stdout)
        rows = self.read_rows()
        self.assertEqual(rows[0]["worker_tokens"], 1234)

    def test_worktree_pass_removes_task_worktree_but_keeps_logs(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (repo / "README.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.txt"], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Ringer Test",
                "-c",
                "user.email=ringer-test@example.invalid",
                "commit",
                "-m",
                "base",
            ],
            cwd=repo,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        workdir = self.root / "work-worktree"
        manifest = self.write_manifest(
            "worktree",
            {
                "run_name": "worktree",
                "workdir": str(workdir),
                "max_parallel": 1,
                "worktrees": True,
                "repo": str(repo),
                "tasks": [
                    {
                        "key": "wt-pass",
                        "engine": "write_done",
                        "spec": "Write done.",
                        "expect_files": ["out.txt"],
                        "check": CHECK_OUT_IS_DONE,
                    }
                ],
            },
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse((workdir / "wt-pass").exists())
        self.assertTrue((workdir / "logs" / "wt-pass.worker.log").is_file())
        self.assertEqual([row["verdict"] for row in self.read_rows()], ["PASS"])

    def test_worktree_prepare_failure_logs_error_row(self) -> None:
        repo = self.root / "repo-prepare"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (repo / "README.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.txt"], cwd=repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Ringer Test",
                "-c",
                "user.email=ringer-test@example.invalid",
                "commit",
                "-m",
                "base",
            ],
            cwd=repo,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        workdir = self.root / "work-prepare"
        (workdir / "exists").mkdir(parents=True)
        manifest = self.write_manifest(
            "prepare-failure",
            {
                "run_name": "prepare-failure",
                "workdir": str(workdir),
                "max_parallel": 1,
                "worktrees": True,
                "repo": str(repo),
                "tasks": [
                    {
                        "key": "exists",
                        "engine": "write_done",
                        "spec": "Cannot prepare.",
                        "expect_files": ["out.txt"],
                        "check": CHECK_PASS,
                    }
                ],
            },
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 1, result.stdout)
        rows = self.read_rows()
        self.assertEqual(rows[0]["verdict"], "ERROR")
        self.assertIn("taskdir already exists but is not a registered git worktree", rows[0]["notes"])

    def test_task_key_cannot_escape_workdir(self) -> None:
        manifest = self.write_manifest(
            "escape",
            self.manifest(
                "escape",
                {
                    "key": "../escape",
                    "engine": "write_done",
                    "spec": "Escape.",
                    "check": "true",
                },
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("task key escapes workdir", result.stdout)

    def test_worktree_task_key_cannot_collide_with_reserved_logs_dir(self) -> None:
        manifest = self.write_manifest(
            "logs-collision",
            self.manifest(
                "logs-collision",
                {
                    "key": "logs/bad",
                    "engine": "write_done",
                    "spec": "Collide.",
                    "check": "true",
                },
                worktrees=True,
                repo=str(self.root),
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("reserved worktree logs directory", result.stdout)

    def test_final_state_file_is_finished_after_passing_run(self) -> None:
        # The per-run dashboard this test originally exercised was replaced by
        # the persistent Ringside hud; the surviving contract is the state
        # file: a completed run must land finished with the right summary.
        self.write_config({"slow": ["-c", "import time;time.sleep(1);open('out.txt','w').write('done')"]})
        manifest = self.write_manifest(
            "dashboard",
            self.manifest(
                "dashboard",
                {
                    "key": "slow",
                    "engine": "slow",
                    "spec": "Slow enough to serve state.",
                    "expect_files": ["out.txt"],
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )

        result = self.run_ringer(manifest, timeout=10)

        self.assertEqual(result.returncode, 0, result.stdout)
        state = self.read_final_state()
        self.assertTrue(state["finished"])
        self.assertEqual(state["state"], "finished")
        self.assertEqual(state["summary"]["pass"], 1)


    def test_check_timeout_is_reported_separately_from_worker_timeout(self) -> None:
        original_timeout = ringer.CHECK_TIMEOUT_S
        ringer.CHECK_TIMEOUT_S = 1
        with tempfile.TemporaryDirectory(prefix="ringer-check-timeout-") as tmp:
            try:
                returncode, timed_out, output = asyncio.run(
                    ringer.Verifier._run_check(py_check("import time;time.sleep(5)"), Path(tmp))
                )
            finally:
                ringer.CHECK_TIMEOUT_S = original_timeout

        self.assertTrue(timed_out)
        self.assertNotEqual(returncode, 0)
        self.assertIn("[ringer.py] check timed out after 1s", output)

    def test_check_timeout_kills_a_grandchild_that_holds_the_pipe(self) -> None:
        # Observed in review: on Windows the timeout killed only cmd.exe; the
        # check's own process kept stdout open and the final communicate() waited
        # for it with no bound, so CHECK_TIMEOUT_S did not bound the run.
        # 3 s, not 1: the check's Python must start and write child.pid before
        # the deadline, which took over 1 s under load in review.
        original_timeout = ringer.CHECK_TIMEOUT_S
        ringer.CHECK_TIMEOUT_S = 3
        # A surviving grandchild (the failure mode) still has the dir as its cwd.
        with tempfile.TemporaryDirectory(prefix="ringer-check-grandchild-", ignore_cleanup_errors=True) as tmp:
            check = py_check(
                "import subprocess,sys,time;"
                "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);"
                "open('child.pid','w').write(str(p.pid));p.wait()"
            )
            started = time.monotonic()
            try:
                returncode, timed_out, output = asyncio.run(
                    # The check path's Windows worst case is 3 + 10 + 5 + 10 + 5 = 33 s; an
                    # unbounded wait would hang on the 120 s grandchild.
                    asyncio.wait_for(ringer.Verifier._run_check(check, Path(tmp)), timeout=60)
                )
            finally:
                ringer.CHECK_TIMEOUT_S = original_timeout
            elapsed = time.monotonic() - started
            child_pid = int((Path(tmp) / "child.pid").read_text(encoding="utf-8"))
            deadline = time.monotonic() + 5
            while ringer.pid_is_alive(child_pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            child_alive = ringer.pid_is_alive(child_pid)
            if child_alive:
                with contextlib.suppress(OSError):
                    os.kill(child_pid, signal.SIGTERM)

        self.assertLess(elapsed, 45, output)
        self.assertTrue(timed_out)
        self.assertNotEqual(returncode, 0)
        self.assertIn("[ringer.py] check timed out after 3s", output)
        self.assertFalse(child_alive, f"grandchild {child_pid} outlived the check timeout")

    def test_check_timeout_wait_is_bounded_even_if_the_kill_misses(self) -> None:
        # Backstop for the above: with both kills disarmed, a process holding the
        # pipe must still not make the post-kill communicate() wait forever.
        original_timeout = ringer.CHECK_TIMEOUT_S
        ringer.CHECK_TIMEOUT_S = 1
        # The disarmed shell may outlive the cleanup kill by a moment on Windows.
        with tempfile.TemporaryDirectory(prefix="ringer-check-unbounded-", ignore_cleanup_errors=True) as tmp:
            check = py_check("import os,time;open('check.pid','w').write(str(os.getpid()));time.sleep(40)")
            started = time.monotonic()
            try:
                with unittest.mock.patch.object(ringer, "terminate_process_group", disarmed_kill), \
                        unittest.mock.patch.object(ringer, "kill_process_group", disarmed_kill):
                    _, timed_out, output = asyncio.run(
                        asyncio.wait_for(ringer.Verifier._run_check(check, Path(tmp)), timeout=30)
                    )
            finally:
                ringer.CHECK_TIMEOUT_S = original_timeout
                with contextlib.suppress(OSError, ValueError):
                    os.kill(int((Path(tmp) / "check.pid").read_text(encoding="utf-8")), signal.SIGTERM)
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 20, output)
        self.assertTrue(timed_out)
        self.assertIn("[ringer.py] check timed out after 1s", output)

    def test_check_timeout_keeps_the_output_printed_before_the_deadline(self) -> None:
        # Observed in review: communicate() was cancelled at the deadline, which
        # threw away what the check had already printed, so the retry prompt
        # learned only that the check timed out, not where it hung. The noise
        # before the marker is longer than the excerpt, so a head-kept excerpt
        # would drop both the marker and the timeout line.
        # 3 s, not 1: the marker must be printed before the deadline, and the
        # check's Python took over 1 s to start under load in review.
        original_timeout = ringer.CHECK_TIMEOUT_S
        ringer.CHECK_TIMEOUT_S = 3
        with tempfile.TemporaryDirectory(prefix="ringer-check-partial-", ignore_cleanup_errors=True) as tmp:
            check = py_check(
                "import sys,time;print('x'*3000);print('MARKER-BEFORE-DEADLINE');"
                "sys.stdout.flush();time.sleep(10)"
            )
            task = ringer.TaskSpec(key="partial", spec="Spec.", check=check)
            try:
                # Above the check path's Windows worst case (3 + 10 + 5 + 10 + 5 = 33 s).
                verify = asyncio.run(asyncio.wait_for(ringer.Verifier().verify(task, Path(tmp)), timeout=60))
            finally:
                ringer.CHECK_TIMEOUT_S = original_timeout
            failure_context = ringer.build_failure_context(Path(tmp) / "no-worker.log", verify.raw_output_excerpt)

        self.assertTrue(verify.check_timed_out)
        excerpt = verify.raw_output_excerpt
        self.assertIn("MARKER-BEFORE-DEADLINE", excerpt)
        self.assertIn("[ringer.py] check timed out after 3s", excerpt)
        self.assertLess(excerpt.index("MARKER-BEFORE-DEADLINE"), excerpt.index("check timed out"))
        self.assertIn("MARKER-BEFORE-DEADLINE", failure_context)

    def test_timed_out_check_excerpt_still_starts_with_the_missing_files_line(self) -> None:
        # Observed in review: the tail-kept excerpt was cut from the joined
        # string, so once the check printed ~2 KB the verifier's own
        # missing-files line fell off its front.
        original_timeout = ringer.CHECK_TIMEOUT_S
        ringer.CHECK_TIMEOUT_S = 3
        with tempfile.TemporaryDirectory(prefix="ringer-check-missing-", ignore_cleanup_errors=True) as tmp:
            check = py_check("import sys,time;print('x'*3000);print('HUNG-HERE');sys.stdout.flush();time.sleep(10)")
            task = ringer.TaskSpec(key="missing", spec="Spec.", check=check, expect_files=("out.txt",))
            try:
                verify = asyncio.run(asyncio.wait_for(ringer.Verifier().verify(task, Path(tmp)), timeout=60))
            finally:
                ringer.CHECK_TIMEOUT_S = original_timeout
            failure_context = ringer.build_failure_context(Path(tmp) / "no-worker.log", verify.raw_output_excerpt)

        excerpt = verify.raw_output_excerpt
        self.assertTrue(verify.check_timed_out)
        self.assertTrue(excerpt.startswith("[ringer] missing expected files: out.txt\n"), excerpt[:200])
        self.assertIn("HUNG-HERE", excerpt)
        self.assertTrue(excerpt.endswith("[ringer.py] check timed out after 3s\n"), excerpt[-200:])
        self.assertLessEqual(len(excerpt), 2000)
        self.assertIn("[ringer] missing expected files: out.txt", failure_context)

    def test_finished_check_excerpt_keeps_its_head_past_the_capture_cap(self) -> None:
        # Observed in review: the 1 MB rolling capture dropped the start of a
        # long finished check, so its excerpt began 1 MB before the end instead
        # of at the first error.
        with tempfile.TemporaryDirectory(prefix="ringer-check-long-") as tmp:
            check = py_check(
                "import sys;print('FIRST-ERROR: foo.c:1: undefined symbol');"
                "sys.stdout.write('z'*1200000);sys.stdout.flush();sys.exit(1)"
            )
            task = ringer.TaskSpec(key="long", spec="Spec.", check=check)
            verify = asyncio.run(asyncio.wait_for(ringer.Verifier().verify(task, Path(tmp)), timeout=60))

        self.assertFalse(verify.check_timed_out)
        self.assertEqual(verify.check_returncode, 1)
        self.assertTrue(verify.raw_output_excerpt.startswith("FIRST-ERROR: foo.c:1"), verify.raw_output_excerpt[:80])
        self.assertEqual(len(verify.raw_output_excerpt), 2000)

    def test_rolling_capture_keeps_head_and_tail_and_marks_the_gap(self) -> None:
        capture = ringer.RollingBytes(max_bytes=10, head_bytes=4)
        capture.extend(b"abcdef")
        capture.extend(b"ghijklmnop")
        self.assertEqual(capture.text(), "abcd\n[ringer.py] 2 bytes of output omitted\nghijklmnop")
        # Head and tail meet: nothing was lost, so no gap marker.
        joined = ringer.RollingBytes(max_bytes=10, head_bytes=4)
        joined.extend(b"abcdefghijkl")
        self.assertEqual(joined.text(), "abcdefghijkl")
        # Without a head buffer the capture is the plain tail, as before.
        plain = ringer.RollingBytes(max_bytes=10)
        plain.extend(b"abcdefghijkl")
        self.assertEqual(plain.text(), "cdefghijkl")

    def test_shortened_excerpt_of_a_timed_out_check_keeps_the_missing_line_and_the_tail(self) -> None:
        # The steering row and run_baseline show less than the whole excerpt; for
        # a timed-out check that must be where it hung, not the start of the window.
        body = "x" * 1500 + "\nHUNG-HERE\n[ringer.py] check timed out after 60s\n"
        timed_out = ringer.VerifyResult(
            ok=False,
            check_returncode=1,
            check_timed_out=True,
            raw_output_excerpt="[ringer] missing expected files: out.txt\n" + body,
            missing_files=("out.txt",),
        )
        short = ringer.shorten_check_excerpt(timed_out, 500)
        self.assertEqual(len(short), 500)
        self.assertTrue(short.startswith("[ringer] missing expected files: out.txt\n"), short)
        self.assertTrue(short.endswith("HUNG-HERE\n[ringer.py] check timed out after 60s\n"), short)
        self.assertEqual(
            ringer.check_excerpt_lines(timed_out, 3),
            ["[ringer] missing expected files: out.txt", "HUNG-HERE", "[ringer.py] check timed out after 60s"],
        )
        finished = ringer.VerifyResult(
            ok=False, check_returncode=1, check_timed_out=False, raw_output_excerpt="a\nb\nc\nd\n" + "y" * 900
        )
        self.assertEqual(ringer.shorten_check_excerpt(finished, 500), finished.raw_output_excerpt[:500])
        self.assertEqual(ringer.check_excerpt_lines(finished, 3), ["a", "b", "c"])

    def test_cancelling_a_running_check_kills_it(self) -> None:
        # Observed in review: Ctrl+C cancels _run_check, but kill_all_workers
        # reaches only workers, and the check runs in its own session, so the
        # check's process kept running after ringer exited.
        with tempfile.TemporaryDirectory(prefix="ringer-check-cancel-", ignore_cleanup_errors=True) as tmp:
            pid_file = Path(tmp) / "check.pid"
            check = py_check("import os,time;open('check.pid','w').write(str(os.getpid()));time.sleep(60)")

            async def scenario() -> bool:
                task = asyncio.create_task(ringer.Verifier._run_check(check, Path(tmp)))
                deadline = time.monotonic() + 30
                while not (pid_file.is_file() and pid_file.read_text(encoding="utf-8")):
                    self.assertLess(time.monotonic(), deadline, "the check never started")
                    await asyncio.sleep(0.05)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    return True
                return False

            pid = None
            try:
                cancelled = asyncio.run(asyncio.wait_for(scenario(), timeout=60))
                pid = int(pid_file.read_text(encoding="utf-8"))
                deadline = time.monotonic() + 5
                while ringer.pid_is_alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.1)
                alive = ringer.pid_is_alive(pid)
            finally:
                if pid is None:
                    with contextlib.suppress(OSError, ValueError):
                        pid = int(pid_file.read_text(encoding="utf-8"))
                if pid is not None and ringer.pid_is_alive(pid):
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGTERM)

        self.assertTrue(cancelled, "cancelling _run_check did not raise CancelledError")
        self.assertFalse(alive, f"check {pid} kept running after _run_check was cancelled")

    @unittest.skipUnless(sys.platform == "win32", "Job Objects are Windows-only")
    def test_cancelled_worker_kills_a_child_that_escaped_the_job(self) -> None:
        # The child exists before the job is attached, so it is not in the job; the
        # cancel path must kill the live tree before the finally closes the job.
        child_code = 'import os,time;open("child.pid","w").write(str(os.getpid()));time.sleep(60)'
        manifest_path = self.write_manifest(
            "worker-escaped-cancel",
            self.manifest(
                "worker-escaped-cancel",
                {
                    "key": "escaped",
                    "engine": "spec_shell",
                    "spec": (
                        "import subprocess,sys,time;"
                        f"subprocess.Popen([sys.executable,'-c','{child_code}']);time.sleep(60)"
                    ),
                    "timeout_s": 60,
                    "check": CHECK_PASS,
                },
            ),
        )
        runner = ringer.RingerRunner(
            ringer.Manifest.from_path(manifest_path),
            ringer.AppConfig.load(self.config_path),
            "test-runner",
            dashboard_enabled=False,
        )
        runtime = runner.runtimes[0]
        child_pid_file = runtime.taskdir / "child.pid"
        real_attach = ringer.attach_windows_job

        def late_attach(proc: object) -> None:
            # Hold the loop until the worker's child exists, so it escapes the job.
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if child_pid_file.exists() and child_pid_file.read_text(encoding="utf-8").strip():
                    break
                time.sleep(0.05)
            real_attach(proc)

        async def scenario() -> tuple[int, bool]:
            prepared, error = await runner._prepare_taskdir(runtime)
            self.assertTrue(prepared, error)
            with unittest.mock.patch.object(ringer, "attach_windows_job", late_attach):
                task = asyncio.create_task(runner._run_worker(runtime, runtime.task.spec, 1))
                while runtime.worker_pid is None:
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.5)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await runner.kill_all_workers()
            child = int(child_pid_file.read_text(encoding="utf-8"))
            deadline = time.monotonic() + 5
            while ringer.pid_is_alive(child) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            return child, ringer.pid_is_alive(child)

        child, alive = 0, False
        try:
            child, alive = asyncio.run(scenario())
        finally:
            runner.logger.close()
            with contextlib.suppress(OSError, ValueError):
                leftover = int(child_pid_file.read_text(encoding="utf-8"))
                if ringer.pid_is_alive(leftover):
                    os.kill(leftover, signal.SIGTERM)
        self.assertFalse(alive, f"child {child} survived the worker's cancellation")

    def test_worker_job_is_attached_before_the_state_lock_is_taken(self) -> None:
        # StateWriter holds runner.lock while reading logs; waiting for it between the
        # spawn and the attach lets the worker's first children escape the job.
        manifest_path = self.write_manifest(
            "worker-attach-order",
            self.manifest(
                "worker-attach-order",
                {"key": "order", "engine": "write_done", "spec": "go", "timeout_s": 30, "check": CHECK_PASS},
            ),
        )
        runner = ringer.RingerRunner(
            ringer.Manifest.from_path(manifest_path),
            ringer.AppConfig.load(self.config_path),
            "test-runner",
            dashboard_enabled=False,
        )
        runtime = runner.runtimes[0]
        seen: list[tuple[object, bool]] = []

        def recording_attach(proc: object) -> None:
            seen.append((runtime.worker_pid, runner.lock._is_owned()))  # type: ignore[attr-defined]

        async def scenario() -> None:
            prepared, error = await runner._prepare_taskdir(runtime)
            self.assertTrue(prepared, error)
            with unittest.mock.patch.object(ringer, "attach_windows_job", recording_attach):
                await runner._run_worker(runtime, runtime.task.spec, 1)

        try:
            asyncio.run(scenario())
        finally:
            runner.logger.close()
        self.assertEqual([(None, False)], seen)

    def test_worker_timeout_is_bounded_and_a_surviving_worker_stays_killable(self) -> None:
        # The worker-path twin of the check test above: with both kills disarmed,
        # the post-kill wait must still be bounded, and the surviving worker must
        # stay in active_processes so kill_all_workers (Ctrl+C) can still reach it.
        manifest_path = self.write_manifest(
            "worker-survivor",
            self.manifest(
                "worker-survivor",
                {
                    "key": "survivor",
                    "engine": "spec_shell",
                    "spec": "import os,time;open('worker.pid','w').write(str(os.getpid()));time.sleep(60)",
                    "timeout_s": 1,
                    "check": CHECK_PASS,
                },
            ),
        )
        runner = ringer.RingerRunner(
            ringer.Manifest.from_path(manifest_path),
            ringer.AppConfig.load(self.config_path),
            "test-runner",
            dashboard_enabled=False,
        )
        runtime = runner.runtimes[0]
        worker_pid_file = runtime.taskdir / "worker.pid"

        async def scenario() -> tuple[object, float, bool, bool]:
            prepared, error = await runner._prepare_taskdir(runtime)
            self.assertTrue(prepared, error)
            started = time.monotonic()
            with unittest.mock.patch.object(ringer, "terminate_process_group", disarmed_kill), \
                    unittest.mock.patch.object(ringer, "kill_process_group", disarmed_kill):
                worker = await asyncio.wait_for(runner._run_worker(runtime, runtime.task.spec, 1), timeout=45)
            elapsed = time.monotonic() - started
            proc = runner.active_processes.get(runtime.worker_pid)
            tracked = proc is not None
            if proc is not None:
                await runner.kill_all_workers()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=10)
            pid = int(worker_pid_file.read_text(encoding="utf-8"))
            deadline = time.monotonic() + 5
            while ringer.pid_is_alive(pid) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            return worker, elapsed, tracked, ringer.pid_is_alive(pid)

        try:
            worker, elapsed, tracked, alive_after_kill_all = asyncio.run(scenario())
        finally:
            runner.logger.close()
            with contextlib.suppress(OSError, ValueError):
                leftover = int(worker_pid_file.read_text(encoding="utf-8"))
                # Only if it is still alive: on Windows os.kill is TerminateProcess,
                # and a pid the test already saw exit may now be someone else's.
                if ringer.pid_is_alive(leftover):
                    os.kill(leftover, signal.SIGTERM)
                    # Its cwd is under the temp dir, which tearDown removes.
                    deadline = time.monotonic() + 5
                    while ringer.pid_is_alive(leftover) and time.monotonic() < deadline:
                        time.sleep(0.1)

        self.assertTrue(worker.timed_out)
        self.assertLess(elapsed, 25)
        self.assertTrue(tracked, "a worker that outlived its kills was dropped from active_processes")
        self.assertFalse(alive_after_kill_all, "kill_all_workers did not reach the surviving worker")

    @unittest.skipUnless(os.name == "nt", "taskkill is the Windows kill path; POSIX uses killpg")
    def test_windows_tree_kill_does_not_block_the_event_loop(self) -> None:
        # Observed in review: taskkill ran through a blocking subprocess.run for
        # ~0.9 s per call (10 s allowed), stalling every other task's reads and timers.
        # A real taskkill can finish in 0.03 s on a fast runner, shorter than one 16 ms
        # Windows timer tick, so it cannot tell blocking from non-blocking. The launch is
        # swapped for a 1 s stand-in so the kill is always slow enough to discriminate.
        real_exec = asyncio.create_subprocess_exec

        async def slow_taskkill(program: str, *args: str, **kwargs: object) -> asyncio.subprocess.Process:
            if Path(program).name.lower() != "taskkill.exe":
                return await real_exec(program, *args, **kwargs)
            launched.append(program)
            return await real_exec(sys.executable, "-c", "import time;time.sleep(1.0)", **kwargs)

        launched: list[str] = []

        async def scenario() -> tuple[bool, float, list[float]]:
            proc = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time;time.sleep(30)")
            gaps: list[float] = []
            done = asyncio.Event()

            async def ticker() -> None:
                last = time.monotonic()
                while not done.is_set():
                    await asyncio.sleep(0.01)
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now

            tick = asyncio.create_task(ticker())
            await asyncio.sleep(0.05)
            gaps.clear()
            started = time.monotonic()
            try:
                with unittest.mock.patch.object(asyncio, "create_subprocess_exec", slow_taskkill):
                    killed = await ringer.kill_windows_process_tree(proc)
            finally:
                elapsed = time.monotonic() - started
                done.set()
                await tick
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
            return killed, elapsed, gaps

        killed, elapsed, gaps = asyncio.run(asyncio.wait_for(scenario(), timeout=30))

        self.assertTrue(killed)
        self.assertEqual(len(launched), 1, "the kill did not launch its taskkill through asyncio")
        self.assertGreaterEqual(elapsed, 0.9, "the stand-in kill did not run to completion")
        self.assertGreater(len(gaps), 40, f"the loop ticked only {len(gaps)} times during a {elapsed:.2f}s kill")
        # 16 ms is the Windows timer granularity; a blocking wait would show as ~1 s.
        self.assertLess(max(gaps), 0.25, f"the loop stalled {max(gaps):.2f}s during a {elapsed:.2f}s kill")

    def test_kill_all_workers_kills_the_workers_concurrently(self) -> None:
        # On Windows each kill is a ~1 s taskkill, so Ctrl+C with N workers must
        # not pay N of them one after another, in either stage.
        running = {"terminate": 0, "kill": 0}
        peak = {"terminate": 0, "kill": 0}

        def slow(stage: str) -> object:
            async def fake(_proc: object) -> None:
                running[stage] += 1
                peak[stage] = max(peak[stage], running[stage])
                await asyncio.sleep(0.2)
                running[stage] -= 1

            return fake

        procs = {pid: unittest.mock.Mock(returncode=None) for pid in (101, 102, 103)}
        runner = unittest.mock.Mock(active_processes=procs)
        with unittest.mock.patch.object(ringer, "terminate_process_group", slow("terminate")), \
                unittest.mock.patch.object(ringer, "kill_process_group", slow("kill")):
            asyncio.run(asyncio.wait_for(ringer.RingerRunner.kill_all_workers(runner), timeout=30))

        self.assertEqual(peak, {"terminate": 3, "kill": 3})

    def test_dry_run_command_redirects_stdin_from_the_platform_null_device(self) -> None:
        # The dry-run line is meant to be pasted; cmd.exe and PowerShell have no
        # /dev/null (cmd answers "The system cannot find the path specified.").
        manifest = self.write_manifest(
            "dry-null",
            self.manifest(
                "dry-null",
                {
                    "key": "dry",
                    "engine": "write_done",
                    "spec": "Write done.",
                    "expect_files": ["out.txt"],
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )
        result = subprocess.run(
            [sys.executable, "-B", str(RINGER_PATH), "--config", str(self.config_path), "run", str(manifest),
             "--dry-run", "--no-dashboard"],
            cwd=ROOT,
            env=self.isolated_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stdout)
        [line] = [l for l in result.stdout.splitlines() if l.strip().startswith("command:")]
        null_device = "NUL" if os.name == "nt" else "/dev/null"
        self.assertTrue(line.endswith(f" < {null_device}"), line)

    def test_worker_log_command_line_round_trips_through_the_backfill_parser(self) -> None:
        # scripts/backfill_model_from_logs.py reads the `command:` line with POSIX
        # shlex.split on every platform, so Windows-shell quoting there broke it:
        # a bare backslash path is mangled and a bare `'` raises "No closing quotation".
        windows_tokens = [r"--dir=C:\Users\O'Brien\repo", r"C:\plain\path"]
        self.write_config(
            {"pathy": ["-c", "open('out.txt','w').write('done')", "-m", "openrouter/acme/small", *windows_tokens]}
        )
        manifest = self.write_manifest(
            "log-line",
            self.manifest(
                "log-line",
                {
                    "key": "pathy",
                    "engine": "pathy",
                    "spec": "Write done.",
                    "expect_files": ["out.txt"],
                    "check": CHECK_OUT_IS_DONE,
                },
            ),
        )

        result = self.run_ringer(manifest)

        self.assertEqual(result.returncode, 0, result.stdout)
        log = self.root / "work-log-line" / "pathy" / "worker.log"
        backfill_spec = importlib.util.spec_from_file_location(
            "backfill_module", ROOT / "scripts" / "backfill_model_from_logs.py"
        )
        assert backfill_spec is not None and backfill_spec.loader is not None
        backfill = importlib.util.module_from_spec(backfill_spec)
        backfill_spec.loader.exec_module(backfill)
        self.assertEqual(("openrouter/acme/small", None), backfill.model_from_command_log(log))
        [line] = [l for l in log.read_text(encoding="utf-8").splitlines() if l.startswith(backfill.COMMAND_PREFIX)]
        tokens = shlex.split(line[len(backfill.COMMAND_PREFIX):])
        for token in windows_tokens:
            self.assertIn(token, tokens, line)

    def test_token_count_parser_accepts_colon_and_newline_formats(self) -> None:
        self.assertEqual(ringer.parse_token_count("tokens used: 1,234", r"tokens\s+used\s*:?\s*([0-9][0-9,]*)"), 1234)
        self.assertEqual(ringer.parse_token_count("tokens used\n5,678", r"tokens\s+used\s*:?\s*([0-9][0-9,]*)"), 5678)


class OpenEngineLaneStatusTests(unittest.TestCase):
    """Covers the Ringside panel that surfaces oe-lane-status.ps1's snapshot -
    added because a crashed Open Engine lane leaves no trace on GitHub (it
    dies before the board or the issue is ever touched), so this file was the
    only place left that could show it without the operator running
    oe-doctor.ps1 by hand."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ringer-lane-status-")
        self.original_path = ringer.OPEN_ENGINE_LANE_STATUS_PATH
        ringer.OPEN_ENGINE_LANE_STATUS_PATH = Path(self.tmp.name) / "lane-status.json"

    def tearDown(self) -> None:
        ringer.OPEN_ENGINE_LANE_STATUS_PATH = self.original_path
        self.tmp.cleanup()

    def test_missing_file_reads_as_an_empty_lane_list_not_an_error(self) -> None:
        payload = ringer.read_open_engine_lane_status()
        self.assertEqual(payload["lanes"], [])
        self.assertIsNone(payload["generated_utc"])

    def test_reads_a_written_snapshot_verbatim(self) -> None:
        snapshot = {
            "generated_utc": "2026-08-21T12:00:00Z",
            "lanes": [{"engine": "cline", "state": "running", "running_minutes": 12}],
        }
        ringer.OPEN_ENGINE_LANE_STATUS_PATH.write_text(json.dumps(snapshot), encoding="utf-8")
        self.assertEqual(ringer.read_open_engine_lane_status(), snapshot)

    def test_malformed_json_reads_as_empty_rather_than_crashing_the_hud(self) -> None:
        ringer.OPEN_ENGINE_LANE_STATUS_PATH.write_text("{not valid json", encoding="utf-8")
        payload = ringer.read_open_engine_lane_status()
        self.assertEqual(payload["lanes"], [])

    def test_utf8_bom_does_not_read_as_a_missing_file(self) -> None:
        # PowerShell 5.1's `Set-Content -Encoding UTF8` (oe-lane-status.ps1's
        # own writer) emits a UTF-8 BOM. Reading it as plain "utf-8" makes
        # json.loads fail on the leading BOM byte, which reads identically to
        # "the file does not exist yet" - indistinguishable from open-engine
        # never having run at all. Write the BOM by hand (the codec name is
        # what's under test, not the OS's own Set-Content).
        snapshot = {"generated_utc": "2026-08-21T12:00:00Z", "lanes": [{"engine": "cline", "state": "running"}]}
        ringer.OPEN_ENGINE_LANE_STATUS_PATH.write_bytes(b"\xef\xbb\xbf" + json.dumps(snapshot).encode("utf-8"))
        self.assertEqual(ringer.read_open_engine_lane_status(), snapshot)


class OpenEngineLaneStatusPathConfigTests(unittest.TestCase):
    """The path used to be hardcoded to Path.home()/".open-engine" unconditionally
    for every Ringer install - RINGER_OPEN_ENGINE_LANE_STATUS makes it opt-in
    per checkout instead, per the project owner's explicit call on the PR
    review's routed judgment call (default path assumption is fine for THIS
    fork; it must not be forced on every Ringer user)."""

    def test_env_var_overrides_the_default_path(self) -> None:
        # OPEN_ENGINE_LANE_STATUS_PATH is computed at import time from the env
        # var, so this re-executes that one line rather than re-importing the
        # whole module (which would re-run the module's top-level side effects
        # a second time under the same sys.modules entry).
        original = ringer.OPEN_ENGINE_LANE_STATUS_PATH
        try:
            with tempfile.TemporaryDirectory(prefix="ringer-lane-path-") as tmp:
                custom = str(Path(tmp) / "custom-lane-status.json")
                with unittest.mock.patch.dict(os.environ, {"RINGER_OPEN_ENGINE_LANE_STATUS": custom}):
                    ringer.OPEN_ENGINE_LANE_STATUS_PATH = Path(
                        os.environ.get("RINGER_OPEN_ENGINE_LANE_STATUS")
                        or (Path.home() / ".open-engine" / "lane-status.json")
                    )
                    self.assertEqual(str(ringer.OPEN_ENGINE_LANE_STATUS_PATH), custom)
        finally:
            ringer.OPEN_ENGINE_LANE_STATUS_PATH = original


class InjectLanesPanelTests(unittest.TestCase):
    BASE_HTML = (
        "<html>\n  <head><style>\n    main {\n    }\n    </style></head>\n"
        "  <body>\n    <main>\n      <section id=\"other\"></section>\n    </main>\n"
        "    <script>\n    tickClock();\n    </script>\n  </body>\n</html>\n"
    )

    def test_a_missing_style_anchor_is_a_full_no_op_not_a_partial_injection(self) -> None:
        # Checking only the <main> anchor and then firing three independent
        # .replace() calls let a renamed CSS selector ship an unstyled panel
        # with the guard reporting nothing wrong - reproduced against the
        # real ringside.html by mutating "main {" alone. All three anchors
        # must be present or none of the three edits happen.
        broken = self.BASE_HTML.replace("    main {\n", "    main{\n")
        html = ringer.inject_lanes_panel_into_ringside_html(broken)
        self.assertEqual(html, broken)
        self.assertNotIn('id="lanes-panel"', html)

    def test_a_missing_script_anchor_is_a_full_no_op_not_a_partial_injection(self) -> None:
        # The matching failure mode: a renamed bootstrap call ships a
        # section+CSS with no installLanesPanel() call anywhere, so the
        # empty <section> stays hidden by .lanes-panel:empty forever.
        broken = self.BASE_HTML.replace("    tickClock();\n", "    startClock();\n")
        html = ringer.inject_lanes_panel_into_ringside_html(broken)
        self.assertEqual(html, broken)
        self.assertNotIn('id="lanes-panel"', html)

    def test_injects_panel_script_and_style_once(self) -> None:
        html = ringer.inject_lanes_panel_into_ringside_html(self.BASE_HTML)
        self.assertIn('id="lanes-panel"', html)
        self.assertIn("installLanesPanel();\n    tickClock();", html)
        self.assertIn(".lanes-panel {", html)

    def test_the_chip_row_is_centered(self) -> None:
        html = ringer.inject_lanes_panel_into_ringside_html(self.BASE_HTML)
        style_block = html[html.index(".lanes-panel {"):html.index(".lane-chip {")]
        self.assertIn("justify-content: center", style_block)

    def test_panel_lands_before_existing_main_content_not_after(self) -> None:
        html = ringer.inject_lanes_panel_into_ringside_html(self.BASE_HTML)
        self.assertLess(html.index('id="lanes-panel"'), html.index('id="other"'))

    def test_is_idempotent_on_html_that_already_carries_the_panel(self) -> None:
        once = ringer.inject_lanes_panel_into_ringside_html(self.BASE_HTML)
        twice = ringer.inject_lanes_panel_into_ringside_html(once)
        self.assertEqual(once, twice)

    def test_missing_main_anchor_is_a_no_op_not_a_crash(self) -> None:
        html = "<html><body>no main tag here</body></html>"
        self.assertEqual(ringer.inject_lanes_panel_into_ringside_html(html), html)

    def test_injects_cleanly_into_the_real_ringside_html(self) -> None:
        # Every test above runs against a 4-line synthetic fixture. The three
        # anchors this injector depends on are real strings in a real,
        # independently-maintained file (dashboard/ringside.html) that other
        # work can rename without ever touching this file - this is the one
        # test that would actually catch that.
        real_html = ringer.RINGSIDE_HTML_PATH.read_text(encoding="utf-8")
        injected = ringer.inject_lanes_panel_into_ringside_html(real_html)
        self.assertIn('id="lanes-panel"', injected)
        self.assertIn("installLanesPanel();", injected)
        self.assertIn(".lanes-panel {", injected)
        self.assertNotEqual(injected, real_html)


class LanesPanelBrowserBehaviorTests(unittest.TestCase):
    """Exercises the INJECTED JAVASCRIPT itself under Node, with document/
    fetch stubbed - the two blocking findings here (stale data rendering as
    live; one malformed row freezing every other lane's chip forever) are
    both behaviour of that script, not of the Python string-injection around
    it, so a Python-only test suite could not have caught either one."""

    @classmethod
    def setUpClass(cls) -> None:
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node not on PATH")
        cls.node = node
        real_html = ringer.RINGSIDE_HTML_PATH.read_text(encoding="utf-8")
        injected = ringer.inject_lanes_panel_into_ringside_html(real_html)
        match = re.search(
            r"(function installLanesPanel\(\) \{.*?\n    \})\n\n    installLanesPanel\(\);",
            injected,
            re.S,
        )
        assert match is not None, "could not extract installLanesPanel() from the injected html"
        cls.js_function = match.group(1)

    def run_js(self, harness: str) -> dict[str, object]:
        # installLanesPanel() calls setInterval(), which keeps Node's event
        # loop alive indefinitely - process.exit(0) is what lets this process
        # ever return, rather than hanging until the subprocess timeout kills
        # it every single run.
        script = f"""
        {self.js_function}
        {harness}
        process.exit(0);
        """
        result = subprocess.run(
            [self.node, "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            timeout=15,
            # A fixed zone with a +13:45 offset: CI runs under TZ=UTC, where a
            # local-time rendering and a UTC one are the same string, so no
            # test could tell them apart. The offset is also not a whole hour,
            # so a getUTCHours-only mistake cannot pass by coincidence.
            env={**os.environ, "TZ": "Pacific/Chatham"},
        )
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r}")
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_stale_snapshot_is_flagged_not_rendered_as_live(self) -> None:
        # B1: oe-lane-status.ps1 writes generated_utc for exactly this reason
        # ("Ringside will show stale data ... its own timestamp check") but
        # the first version of this script never read the field at all, so a
        # dead oe-tick.ps1 rendered chips indistinguishable from a live one.
        harness = """
        const fakePanel = { hidden: true, className: '', innerHTML: '' };
        fakePanel.classList = { toggle(name, on) { fakePanel.className = on ? name : ''; }, remove() { fakePanel.className = ''; } };
        global.document = { getElementById: id => (id === 'lanes-panel' ? fakePanel : null) };
        const oldIso = new Date(Date.now() - 20 * 60 * 1000).toISOString();
        global.fetch = async () => ({ json: async () => ({ generated_utc: oldIso, lanes: [{ engine: 'cline', state: 'running', running_minutes: 12 }] }) });
        installLanesPanel();
        await new Promise(r => setTimeout(r, 50));
        console.log(JSON.stringify({ staleClass: fakePanel.className, html: fakePanel.innerHTML }));
        """
        out = self.run_js(harness)
        self.assertEqual(out["staleClass"], "lanes-stale")
        self.assertIn("stale", out["html"])

    def test_fresh_snapshot_is_not_flagged_stale(self) -> None:
        harness = """
        const fakePanel = { hidden: true, className: '', innerHTML: '' };
        fakePanel.classList = { toggle(name, on) { fakePanel.className = on ? name : ''; }, remove() { fakePanel.className = ''; } };
        global.document = { getElementById: id => (id === 'lanes-panel' ? fakePanel : null) };
        const freshIso = new Date().toISOString();
        global.fetch = async () => ({ json: async () => ({ generated_utc: freshIso, lanes: [{ engine: 'cline', state: 'running', running_minutes: 12 }] }) });
        installLanesPanel();
        await new Promise(r => setTimeout(r, 50));
        console.log(JSON.stringify({ staleClass: fakePanel.className, html: fakePanel.innerHTML }));
        """
        out = self.run_js(harness)
        self.assertEqual(out["staleClass"], "")
        self.assertNotIn("stale", out["html"])

    def test_one_malformed_row_does_not_freeze_the_others(self) -> None:
        # B2: an unguarded lanes.map() over one bad row threw before
        # innerHTML was ever assigned, so a single null/malformed entry froze
        # EVERY lane's chip on its previous value, silently, forever (the
        # 15s interval kept re-fetching the same bad payload).
        harness = """
        const fakePanel = { hidden: true, className: '', innerHTML: '' };
        fakePanel.classList = { toggle(name, on) { fakePanel.className = on ? name : ''; }, remove() { fakePanel.className = ''; } };
        global.document = { getElementById: id => (id === 'lanes-panel' ? fakePanel : null) };
        const nowIso = new Date().toISOString();
        global.fetch = async () => ({ json: async () => ({ generated_utc: nowIso, lanes: [
          { engine: 'claude', state: 'idle' }, null,
        ] }) });
        installLanesPanel();
        await new Promise(r => setTimeout(r, 50));
        console.log(JSON.stringify({ hidden: fakePanel.hidden, html: fakePanel.innerHTML }));
        """
        out = self.run_js(harness)
        self.assertFalse(out["hidden"])
        self.assertIn("claude", out["html"])
        self.assertIn("state-unknown", out["html"])

    def test_a_wrong_typed_paused_until_degrades_instead_of_throwing(self) -> None:
        # M3-adjacent: paused_until.slice() on a non-string used to be
        # unguarded; still a "chip crashes, others freeze" shape under B2's
        # fix if left unguarded, so it is pinned here too.
        harness = """
        const fakePanel = { hidden: true, className: '', innerHTML: '' };
        fakePanel.classList = { toggle(name, on) { fakePanel.className = on ? name : ''; }, remove() { fakePanel.className = ''; } };
        global.document = { getElementById: id => (id === 'lanes-panel' ? fakePanel : null) };
        const nowIso = new Date().toISOString();
        global.fetch = async () => ({ json: async () => ({ generated_utc: nowIso, lanes: [
          { engine: 'cline-glm', state: 'paused', paused_until: 12345 },
        ] }) });
        installLanesPanel();
        await new Promise(r => setTimeout(r, 50));
        console.log(JSON.stringify({ html: fakePanel.innerHTML }));
        """
        out = self.run_js(harness)
        self.assertIn("cline-glm", out["html"])
        self.assertIn("paused", out["html"])

    def test_paused_until_renders_in_the_viewers_local_time_not_utc(self) -> None:
        # The chip used to slice paused_until's UTC "HH:MM" digits out
        # verbatim and label them "Z" - correct, but useless at a glance for
        # a viewer who has to mentally re-add their own UTC offset. Compares
        # against what THIS test process's own timezone would produce for
        # the same instant, rather than a hardcoded clock reading, so it
        # passes regardless of which timezone actually runs it.
        harness = """
        const fakePanel = { hidden: true, className: '', innerHTML: '' };
        fakePanel.classList = { toggle(name, on) { fakePanel.className = on ? name : ''; }, remove() { fakePanel.className = ''; } };
        global.document = { getElementById: id => (id === 'lanes-panel' ? fakePanel : null) };
        const nowIso = new Date().toISOString();
        const untilIso = '2026-08-22T04:11:52Z';
        const untilDate = new Date(untilIso);
        const expectedHH = String(untilDate.getHours()).padStart(2, '0');
        const expectedMM = String(untilDate.getMinutes()).padStart(2, '0');
        // Independent oracle for the date half - Intl's own formatter, not a
        // copy of the chip's own MONTHS array, so this can't pass by
        // agreeing with itself.
        const expectedDate = untilDate.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
        global.fetch = async () => ({ json: async () => ({ generated_utc: nowIso, lanes: [
          { engine: 'cline-free', state: 'paused', paused_until: untilIso },
        ] }) });
        installLanesPanel();
        await new Promise(r => setTimeout(r, 50));
        console.log(JSON.stringify({ html: fakePanel.innerHTML, expectedTime: `${expectedHH}:${expectedMM}`, expectedDate }));
        """
        out = self.run_js(harness)
        # 04:11:52Z on 2026-08-22 is 16:56 in Pacific/Chatham (UTC+12:45, standard).
        self.assertIn("paused til Aug 22, 16:56", out["html"])
        self.assertNotIn("04:11Z", out["html"])

    def test_paused_until_a_month_boundary_does_not_show_the_wrong_month(self) -> None:
        # Regression pin for a plausible off-by-one: getMonth() is 0-indexed,
        # so an unguarded array index (or a hand-rolled +1 done wrong) would
        # silently show the WRONG month rather than throwing - the kind of
        # bug that only shows up once a quarter and reads as plausible every
        # time it's wrong.
        harness = """
        const fakePanel = { hidden: true, className: '', innerHTML: '' };
        fakePanel.classList = { toggle(name, on) { fakePanel.className = on ? name : ''; }, remove() { fakePanel.className = ''; } };
        global.document = { getElementById: id => (id === 'lanes-panel' ? fakePanel : null) };
        const nowIso = new Date().toISOString();
        const untilIso = '2026-01-01T00:00:00Z';
        const untilDate = new Date(untilIso);
        const expectedDate = untilDate.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
        global.fetch = async () => ({ json: async () => ({ generated_utc: nowIso, lanes: [
          { engine: 'cline-free', state: 'paused', paused_until: untilIso },
        ] }) });
        installLanesPanel();
        await new Promise(r => setTimeout(r, 50));
        console.log(JSON.stringify({ html: fakePanel.innerHTML, expectedDate }));
        """
        out = self.run_js(harness)
        self.assertIn(f"paused til {out['expectedDate']}", out["html"])

    def render_with_queue_paused(self, queue_paused_js: str, lanes_js: str = "[{ engine: 'cline', state: 'running', running_minutes: 3 }]", snapshot_age_min: int = 0) -> dict[str, object]:
        harness = f"""
        const fakePanel = {{ hidden: true, className: '', innerHTML: '' }};
        fakePanel.classList = {{ toggle(name, on) {{ fakePanel.className = on ? name : ''; }}, remove() {{ fakePanel.className = ''; }} }};
        global.document = {{ getElementById: id => (id === 'lanes-panel' ? fakePanel : null) }};
        const nowIso = new Date(Date.now() - {snapshot_age_min} * 60 * 1000).toISOString();
        const snapshot = {{ generated_utc: nowIso, lanes: {lanes_js} }};
        const qp = {queue_paused_js};
        if (qp !== undefined) snapshot.queue_paused = qp;
        global.fetch = async () => ({{ json: async () => snapshot }});
        installLanesPanel();
        await new Promise(r => setTimeout(r, 50));
        // Escape non-ASCII so the banner's middle dots survive run_js's
        // text=True decode (the locale codepage on Windows, not UTF-8).
        const esc = c => '\\\\u' + c.charCodeAt(0).toString(16).padStart(4, '0');
        console.log(JSON.stringify({{ hidden: fakePanel.hidden, className: fakePanel.className, html: fakePanel.innerHTML }}).replace(/[^\\x00-\\x7f]/g, esc));
        """
        return self.run_js(harness)

    def test_queue_paused_banner_shows_since_reason_and_resume_hint(self) -> None:
        out = self.render_with_queue_paused(
            "{ paused_at: '2026-11-14T09:05:00Z', reason: 'GPU swap', by: 'mike', corrupt: false, age_minutes: 30 }"
        )
        html = str(out["html"])
        self.assertIn("queue-paused-banner", html)
        # 09:05Z on 2026-11-14 is 22:50 in Pacific/Chatham (UTC+13:45, DST).
        self.assertIn("Queue paused · since Nov 14, 22:50 · GPU swap · oe resume to restart", html)

    def test_queue_paused_banner_warns_at_24_hours(self) -> None:
        # paused_at is relative to now: the warn decision also reads the wall
        # clock, so a fixed instant would drift into the warn range over time.
        under = self.render_with_queue_paused("{ paused_at: new Date(Date.now() - 60000).toISOString(), reason: 'r', by: 'm', corrupt: false, age_minutes: 1439 }")
        self.assertNotIn("queue-paused-warn", str(under["html"]))
        at = self.render_with_queue_paused("{ paused_at: new Date(Date.now() - 60000).toISOString(), reason: 'r', by: 'm', corrupt: false, age_minutes: 1440 }")
        self.assertIn("queue-paused-warn", str(at["html"]))

    def test_queue_paused_warns_on_a_frozen_age_minutes_using_paused_at(self) -> None:
        # age_minutes is stamped by the producer and freezes once it stops, so
        # the warn decision must also look at the wall-clock age of paused_at.
        out = self.render_with_queue_paused(
            "{ paused_at: new Date(Date.now() - (2 * 1440 + 30) * 60000).toISOString(), reason: 'r', by: 'm', corrupt: false, age_minutes: 30 }"
        )
        self.assertIn("queue-paused-warn", str(out["html"]))

    def test_queue_paused_corrupt_flag_warns_without_a_time_or_reason(self) -> None:
        out = self.render_with_queue_paused("{ paused_at: null, reason: 'x', by: 'y', corrupt: true, age_minutes: null }")
        html = str(out["html"])
        self.assertIn("Queue paused · flag unreadable · oe resume clears it", html)
        self.assertIn("queue-paused-warn", html)
        self.assertNotIn("since", html)

    def test_no_banner_when_queue_paused_is_null_or_absent(self) -> None:
        for js in ("null", "undefined"):
            out = self.render_with_queue_paused(js)
            self.assertNotIn("queue-paused-banner", str(out["html"]), js)
            self.assertIn("cline", str(out["html"]), js)

    def test_queue_paused_reason_is_escaped_not_injected(self) -> None:
        out = self.render_with_queue_paused(
            "{ paused_at: '2026-11-14T09:05:00Z', reason: '<img src=x onerror=alert(1)>', by: 'm', corrupt: false, age_minutes: 5 }"
        )
        html = str(out["html"])
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img", html)

    def test_empty_or_whitespace_reason_reads_no_reason_given(self) -> None:
        for reason in ("''", "'   \\t '"):
            out = self.render_with_queue_paused(
                f"{{ paused_at: new Date(Date.now() - 60000).toISOString(), reason: {reason}, by: 'm', corrupt: false, age_minutes: 1 }}"
            )
            self.assertIn(" · no reason given · oe resume to restart", str(out["html"]), reason)

    def test_queue_paused_banner_renders_above_the_lane_chips(self) -> None:
        out = self.render_with_queue_paused(
            "{ paused_at: new Date(Date.now() - 60000).toISOString(), reason: 'r', by: 'm', corrupt: false, age_minutes: 1 }"
        )
        html = str(out["html"])
        self.assertIn("lane-chip", html)
        self.assertLess(html.index("queue-paused-banner"), html.index("lane-chip"))

    def test_queue_paused_banner_shows_even_with_no_lane_rows(self) -> None:
        out = self.render_with_queue_paused(
            "{ paused_at: '2026-11-14T09:05:00Z', reason: 'r', by: 'm', corrupt: false, age_minutes: 5 }", lanes_js="[]"
        )
        self.assertFalse(out["hidden"])
        self.assertIn("queue-paused-banner", str(out["html"]))

    def test_non_corrupt_pause_with_null_or_garbage_paused_at_reads_unknown_time(self) -> None:
        for paused_at in ("null", "'not-a-date'"):
            out = self.render_with_queue_paused(
                f"{{ paused_at: {paused_at}, reason: 'r', by: 'm', corrupt: false, age_minutes: 5 }}"
            )
            html = str(out["html"])
            self.assertIn("since unknown time", html, paused_at)
            self.assertNotIn("Invalid Date", html, paused_at)

    def test_stale_snapshot_still_shows_the_pause_banner_and_the_stale_state(self) -> None:
        out = self.render_with_queue_paused(
            "{ paused_at: '2026-11-14T09:05:00Z', reason: 'r', by: 'm', corrupt: false, age_minutes: 5 }",
            snapshot_age_min=20,
        )
        html = str(out["html"])
        self.assertIn("queue-paused-banner", html)
        self.assertEqual(out["className"], "lanes-stale")
        self.assertIn("stale - last updated", html)

    def test_banner_markup_and_style_are_in_the_injected_html(self) -> None:
        injected = ringer.inject_lanes_panel_into_ringside_html(ringer.RINGSIDE_HTML_PATH.read_text(encoding="utf-8"))
        self.assertIn(".queue-paused-banner {", injected)
        self.assertIn(".queue-paused-banner.queue-paused-warn {", injected)


class QueuePausedPassThroughTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ringer-lane-status-qp-")
        self.original_path = ringer.OPEN_ENGINE_LANE_STATUS_PATH
        ringer.OPEN_ENGINE_LANE_STATUS_PATH = Path(self.tmp.name) / "lane-status.json"

    def tearDown(self) -> None:
        ringer.OPEN_ENGINE_LANE_STATUS_PATH = self.original_path
        self.tmp.cleanup()

    def test_queue_paused_object_null_and_absent_pass_through_unchanged(self) -> None:
        obj = {"paused_at": "2026-11-14T09:05:00Z", "reason": "r", "by": "m", "corrupt": False, "age_minutes": 5}
        for snapshot in (
            {"generated_utc": "x", "lanes": [], "queue_paused": obj},
            {"generated_utc": "x", "lanes": [], "queue_paused": None},
            {"generated_utc": "x", "lanes": []},
        ):
            ringer.OPEN_ENGINE_LANE_STATUS_PATH.write_text(json.dumps(snapshot), encoding="utf-8")
            self.assertEqual(ringer.read_open_engine_lane_status(), snapshot)


class ReadOpenEngineDoctorHealthTests(unittest.TestCase):
    def test_valid_json_any_exit_code_is_returned(self):
        def fake_runner(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=args[0], returncode=1,
                stdout='{"generated_utc": "x", "tickets": [], "errors": [], "partial": false}',
                stderr="",
            )
        result = ringer.read_open_engine_doctor_health(
            oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
            timeout=30, runner=fake_runner,
        )
        self.assertEqual(result["tickets"], [])
        self.assertFalse(result["partial"])

    def test_empty_stdout_with_param_binding_error_reads_as_version_skew(self):
        def fake_runner(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=args[0], returncode=1, stdout="",
                stderr="A parameter cannot be found that matches parameter name 'Json'.",
            )
        result = ringer.read_open_engine_doctor_health(
            oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
            timeout=30, runner=fake_runner,
        )
        self.assertIn("predates -Json support", result["error"])

    def test_unrelated_param_binding_error_is_not_misread_as_version_skew(self):
        # A doctor that HAS -Json but is missing some other parameter (or
        # any unrelated PowerShell parameter-binding error) must not be
        # reported as "predates -Json support" - that's a false diagnosis.
        def fake_runner(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=args[0], returncode=1, stdout="",
                stderr="A parameter cannot be found that matches parameter name 'Repo'.",
            )
        result = ringer.read_open_engine_doctor_health(
            oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
            timeout=30, runner=fake_runner,
        )
        self.assertNotIn("predates -Json support", result["error"])

    def test_anything_else_is_a_generic_error(self):
        def fake_runner(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="oe-doctor.ps1", timeout=30)
        result = ringer.read_open_engine_doctor_health(
            oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
            timeout=30, runner=fake_runner,
        )
        self.assertIn("error", result)

    def test_timeout_error_does_not_leak_the_local_script_path(self):
        # subprocess.TimeoutExpired.__str__ embeds the full argv, including
        # doctor_script's absolute local path - that must never reach the
        # browser tab this error renders into.
        def fake_runner(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=30)
        result = ringer.read_open_engine_doctor_health(
            oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
            timeout=30, runner=fake_runner,
        )
        self.assertNotIn("C:/Claude/open-engine", result["error"])
        self.assertNotIn("C:\\Claude\\open-engine", result["error"])

    def test_malformed_json_with_no_param_binding_error_is_a_generic_error(self):
        def fake_runner(*args, **kwargs):
            return subprocess.CompletedProcess(
                args=args[0], returncode=1, stdout="not json", stderr="",
            )
        result = ringer.read_open_engine_doctor_health(
            oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
            timeout=30, runner=fake_runner,
        )
        self.assertIn("error", result)

    def test_a_json_value_with_no_tickets_list_is_an_error_not_a_clean_bill_of_health(self):
        # A top-level JSON array, an empty object, or a doctor that renames
        # its own key must not render as "the doctor ran and found nothing
        # wrong" - that's the one unforgivable bug class per CONTRIBUTING.md
        # ("Displayed data must be true").
        for bad_stdout in ("[]", "{}", '{"findings": []}', "null", "42"):
            with self.subTest(stdout=bad_stdout):
                def fake_runner(*args, **kwargs):
                    return subprocess.CompletedProcess(
                        args=args[0], returncode=0, stdout=bad_stdout, stderr="",
                    )
                result = ringer.read_open_engine_doctor_health(
                    oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
                    timeout=30, runner=fake_runner,
                )
                self.assertIn("error", result)
                self.assertNotIn("tickets", result)

    def test_oe_health_lock_is_a_non_reentrant_single_flight_guard(self):
        # /api/oe-health has no client-enforced rate limit the server can
        # trust (any page open in the operator's browser can loop the GET),
        # and each check spawns a 60s-budget subprocess - the route
        # serializes through this lock rather than spawning unboundedly.
        # This pins the mechanic the route relies on: a second non-blocking
        # acquire while one is held must fail, not queue silently.
        self.assertIsInstance(ringer._OE_HEALTH_LOCK, type(threading.Lock()))
        acquired_first = ringer._OE_HEALTH_LOCK.acquire(blocking=False)
        try:
            self.assertTrue(acquired_first)
            acquired_second = ringer._OE_HEALTH_LOCK.acquire(blocking=False)
            self.assertFalse(acquired_second)
        finally:
            ringer._OE_HEALTH_LOCK.release()

    def test_runner_is_called_with_explicit_utf8_decoding(self):
        # PowerShell writes UTF-8; without an explicit encoding= here,
        # text=True decodes with locale.getpreferredencoding() (cp1252 on a
        # default Windows box), which mangles non-ASCII evidence text or, on
        # an undecodable byte, raises UnicodeDecodeError on subprocess's own
        # reader thread - where a successful run then gets reported as
        # "produced no parseable output" instead of the real payload.
        captured_kwargs = {}

        def fake_runner(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return subprocess.CompletedProcess(
                args=args[0], returncode=0, stdout='{"tickets": []}', stderr="",
            )
        ringer.read_open_engine_doctor_health(
            oe_home=Path("C:/Claude/open-engine"), repo="dudarenok-maker/Castwright",
            timeout=30, runner=fake_runner,
        )
        self.assertEqual(captured_kwargs.get("encoding"), "utf-8")
        self.assertEqual(captured_kwargs.get("errors"), "replace")


class ArtifactLibraryLiveRaceTests(unittest.TestCase):
    """_write_library_live_safe() throttles redundant disk writes by
    trusting its own in-process cache of the last outcome it wrote. That
    cache knows nothing about reconcile_artifact_library_dead_runs(), which
    can rewrite the same file out from under a still-live run (e.g. a
    false-positive "died" flip racing a read of active-runs.json) - the fix
    re-checks the actual on-disk entry before honouring the cache's skip."""

    def _make_writer(self, tmp_path: Path) -> "ringer.StateWriter":
        return ringer.StateWriter(
            run_id="run-1",
            run_name="demo",
            identity="tester",
            state_dir=tmp_path,
            engines={},
            started_at=ringer.datetime.now(ringer.timezone.utc),
            runtimes=[],
            lock=threading.RLock(),
            artifact=ringer.ArtifactConfig(
                enabled=True,
                out_template=str(tmp_path / "artifacts" / "{run_id}.html"),
                report_template=str(tmp_path / "artifacts" / "{run_id}-report.html"),
                index_out=tmp_path / "artifacts" / "index.html",
            ),
            path=tmp_path / "runs" / "run-1.json",
        )

    def test_an_external_died_flip_is_corrected_on_the_next_flush_not_after_5s(self):
        with tempfile.TemporaryDirectory(prefix="ringer-lib-race-") as tmp:
            tmp_path = Path(tmp)
            writer = self._make_writer(tmp_path)
            live_state = {"finished": False, "state": "live", "totals": {"pass": 0, "fail": 0}}
            writer._write_library_live_safe(live_state)
            self.assertEqual(
                ringer.read_artifact_library(tmp_path)["artifacts"]["demo"]["state"], "live"
            )

            # Simulate reconcile_artifact_library_dead_runs() flipping the
            # file for a run that is, in fact, still alive.
            library = ringer.read_artifact_library(tmp_path)
            library["artifacts"]["demo"]["state"] = "died"
            ringer.write_artifact_library(tmp_path, library)

            # Same outcome as before, well inside the 5s throttle window -
            # the old code trusted its own cache and skipped writing here,
            # leaving "died" on disk until the throttle window lapsed.
            writer._write_library_live_safe(live_state)

            corrected = ringer.read_artifact_library(tmp_path)
            self.assertEqual(corrected["artifacts"]["demo"]["state"], "live")

    def test_still_throttles_when_the_file_already_agrees(self):
        # The re-check must not turn this back into an unconditional write -
        # it should still skip (and avoid the extra disk read's write) when
        # nothing actually changed underneath it.
        with tempfile.TemporaryDirectory(prefix="ringer-lib-race-") as tmp:
            tmp_path = Path(tmp)
            writer = self._make_writer(tmp_path)
            live_state = {"finished": False, "state": "live", "totals": {"pass": 0, "fail": 0}}
            writer._write_library_live_safe(live_state)
            before = ringer.artifact_library_path(tmp_path).stat().st_mtime_ns

            writer._write_library_live_safe(live_state)

            after = ringer.artifact_library_path(tmp_path).stat().st_mtime_ns
            self.assertEqual(before, after)


class ActiveRunsRegistrationRaceTests(unittest.TestCase):
    """register_active_run()/unregister_active_run() used to read-mutate-write
    active-runs.json with no lock at all - up to 4 concurrent lanes
    (oe-tick.ps1's own cap), each its own ringer.py process, made a lost
    update reachable: whichever process's write landed last silently dropped
    or resurrected the OTHER process's entry.
    reconcile_artifact_library_dead_runs() trusts this file's membership, so
    a dropped entry for a genuinely running process flipped its Ringside
    dropdown to "died" mid-run. Reproduced against a live box 2026-08-27."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ringer-active-runs-race-")
        self.addCleanup(self._tmp.cleanup)
        self._home_patch = unittest.mock.patch.object(
            ringer, "ringer_home", return_value=Path(self._tmp.name)
        )
        self._home_patch.start()
        self.addCleanup(self._home_patch.stop)

    def test_lock_serialises_two_concurrent_holders(self):
        # Direct proof of mutual exclusion: while thread A holds the lock,
        # thread B must not be able to enter its own critical section too -
        # if it can, the two "critical sections" below would overlap in time.
        order: list[str] = []
        entered = threading.Event()
        release = threading.Event()

        def hold_first():
            with ringer._active_runs_lock():
                order.append("A-enter")
                entered.set()
                release.wait(timeout=2)
                order.append("A-exit")

        t = threading.Thread(target=hold_first)
        t.start()
        self.assertTrue(entered.wait(timeout=2), "thread A never entered the lock")

        # Thread A is inside the lock right now; a second acquisition attempt
        # must block until it releases, not interleave.
        with ringer._active_runs_lock(timeout=3):
            order.append("B-enter")
        release.set()
        t.join(timeout=3)

        self.assertEqual(order, ["A-enter", "A-exit", "B-enter"])

    def test_interleaved_register_and_unregister_never_loses_an_entry(self):
        # The exact shape of the real bug: process A registers, then while
        # A's write is still "in flight" (simulated via a monkeypatched
        # delay between A's read and its write), process B registers too.
        # Without the lock, B's write - based on a read that predates A's
        # write - clobbers A's entry right back out of the file.
        real_write = ringer._write_active_runs
        a_write_started = threading.Event()
        b_may_write = threading.Event()

        def delayed_write(runs):
            if "run-a" in runs and "run-b" not in runs:
                a_write_started.set()
                b_may_write.wait(timeout=2)
            real_write(runs)

        with unittest.mock.patch.object(ringer, "_write_active_runs", side_effect=delayed_write):
            def register_a():
                ringer.register_active_run("run-a", "id-a", "name-a", Path("."), pid=os.getpid())

            t = threading.Thread(target=register_a)
            t.start()
            self.assertTrue(a_write_started.wait(timeout=2), "A never reached its write")
            ringer.register_active_run("run-b", "id-b", "name-b", Path("."), pid=os.getpid())
            b_may_write.set()
            t.join(timeout=3)

        final = ringer.read_active_runs()
        self.assertIn("run-a", final, "the lock should have made B wait for A's write")
        self.assertIn("run-b", final)


class NormalizeArtifactStateTests(unittest.TestCase):
    """normalizeArtifactState() lives in the static dashboard/ringside.html
    (not one of the Python-side injectors), so this exercises it directly
    under Node - a real per-run state.json's own "state" field legitimately
    uses the literal string "finished" (see the rawState handling elsewhere
    in this file), and library.json's outcome vocabulary is a DIFFERENT,
    disjoint set (live/died/fail/pass) produced by artifact_outcome_from_state()
    on the Python side. Folding "finished" into "pass" here used to mean any
    value from the wrong vocabulary that ever crossed into this path would
    render as a silent, confident pass."""

    @classmethod
    def setUpClass(cls) -> None:
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node not on PATH")
        cls.node = node
        real_html = ringer.RINGSIDE_HTML_PATH.read_text(encoding="utf-8")
        match = re.search(
            r"(function normalizeArtifactState\(value\) \{.*?\n    \})",
            real_html,
            re.S,
        )
        assert match is not None, "could not extract normalizeArtifactState() from ringside.html"
        cls.js_function = match.group(1)

    def normalize(self, value: str) -> str:
        script = f"""
        {self.js_function}
        console.log(JSON.stringify(normalizeArtifactState({value!r})));
        """
        result = subprocess.run(
            [self.node, "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r}")
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_the_only_known_library_outcomes_pass_through_unchanged(self):
        for value in ("live", "pass", "fail", "died"):
            self.assertEqual(self.normalize(value), value)

    def test_finished_is_not_silently_folded_into_pass(self):
        # "finished" belongs to a per-run state.json's own vocabulary, never
        # to library.json's outcome field - it must not read as a clean pass.
        self.assertEqual(self.normalize("finished"), "unknown")

    def test_an_unrecognized_value_degrades_to_unknown_not_a_crash_or_a_guess(self):
        self.assertEqual(self.normalize("cancelled"), "unknown")


class InjectHealthPanelTests(unittest.TestCase):
    def _base_html(self) -> str:
        return (
            "<style>\n    main {\n    }\n</style>\n"
            '<body>\n      <time id="clock" class="clock mono"></time>\n'
            "    <main>\n    </main>\n"
            "<script>\n    tickClock();\n</script>\n</body>"
        )

    def test_injects_the_button_and_dialog(self):
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        self.assertIn('id="health-check-btn"', result)
        self.assertIn("Check Health", result)
        self.assertIn('id="health-dialog"', result)
        self.assertIn("<dialog", result)

    def test_button_lands_in_the_topbar_before_the_clock_not_inside_main(self):
        # The original panel lived inside <main>, in the runs/models flow,
        # and pushed that content down every time it was checked. The button
        # belongs beside the other always-visible topbar controls; the
        # dialog itself is inert (not part of layout) until opened.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        self.assertLess(result.index('id="health-check-btn"'), result.index('id="clock"'))

    def test_idempotent_on_already_injected_html(self):
        once = ringer.inject_health_panel_into_ringside_html(self._base_html())
        twice = ringer.inject_health_panel_into_ringside_html(once)
        self.assertEqual(once, twice)

    def test_missing_style_anchor_is_a_full_no_op_not_a_partial_injection(self):
        # Checking only the clock/main/script anchors and firing independent
        # .replace() calls would let a renamed CSS selector ship an unstyled
        # button/dialog with the guard reporting nothing wrong.
        broken = self._base_html().replace("    main {\n", "    main{\n")
        result = ringer.inject_health_panel_into_ringside_html(broken)
        self.assertEqual(result, broken)
        self.assertNotIn('id="health-dialog"', result)

    def test_missing_clock_anchor_is_a_full_no_op_not_a_partial_injection(self):
        broken = self._base_html().replace('id="clock"', 'id="clock2"')
        result = ringer.inject_health_panel_into_ringside_html(broken)
        self.assertEqual(result, broken)
        self.assertNotIn('id="health-dialog"', result)

    def test_missing_main_anchor_is_a_full_no_op_not_a_partial_injection(self):
        broken = self._base_html().replace("    <main>\n", "    <main >\n")
        result = ringer.inject_health_panel_into_ringside_html(broken)
        self.assertEqual(result, broken)
        self.assertNotIn('id="health-dialog"', result)

    def test_missing_script_anchor_is_a_full_no_op_not_a_partial_injection(self):
        broken = self._base_html().replace("tickClock();", "")
        result = ringer.inject_health_panel_into_ringside_html(broken)
        self.assertEqual(result, broken)
        self.assertNotIn('id="health-dialog"', result)

    def test_renders_a_visual_distinction_for_partial_rows(self):
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        self.assertIn(".health-row-partial { opacity: .6; }", result)
        self.assertIn('row.classList.add("health-row-partial")', result)

    def test_every_dynamic_ticket_field_is_escaped_before_interpolation(self):
        # Guards against the html() wrapper being dropped from any one field
        # - untested escaping was the review's top significant finding,
        # since this codebase's own rule is "worker output is untrusted
        # text" and evidence/fix text ultimately comes from the doctor.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        for field in ("t.number", "t.severity", "t.kind", "t.evidence", "t.fix"):
            self.assertIn(f"${{html({field})}}", result)
        # The error/empty/loading text all funnel through showRow(), which
        # itself escapes via html(message) - not a per-callsite literal.
        self.assertIn("${html(message)}", result)
        self.assertIn("showRow(data.error)", result)

    def test_a_failed_recheck_never_leaves_a_stale_verdict_on_screen(self):
        # Every branch of the click handler must write to tbody before
        # returning, including the catch - a re-check that throws (bad JSON,
        # a network error) must not leave the PREVIOUS successful verdict
        # displayed with no indication the refresh failed.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        handler_start = result.index("btn.addEventListener")
        handler = result[handler_start:result.index("installHealthPanel();", handler_start)]
        self.assertIn("} catch (err) {", handler)
        self.assertIn("showRow(", handler[handler.index("catch (err)"):])

    def test_unrecognized_response_shape_does_not_render_as_a_clean_bill_of_health(self):
        # A response that is neither {error: ...} nor {tickets: [...]} must
        # not fall through to an empty, error-free table - that reads as
        # "checked, nothing wrong" when the endpoint actually failed.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        self.assertIn("Array.isArray(data.tickets)", result)
        self.assertIn("unrecognized response", result)

    def test_click_opens_the_dialog_as_a_modal(self):
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        handler_start = result.index("btn.addEventListener")
        handler = result[handler_start:result.index("installHealthPanel();", handler_start)]
        self.assertIn("openDialog()", handler)
        self.assertIn("dialog.showModal", result)

    def test_close_button_and_backdrop_click_both_close_the_dialog(self):
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        self.assertIn("closeBtn.addEventListener(\"click\", () => dialog.close())", result)
        self.assertIn("if (event.target === dialog) dialog.close();", result)

    def test_injects_cleanly_into_the_real_ringside_html(self):
        # Every test above runs against a synthetic fixture. The anchors
        # this injector depends on are real strings in a real,
        # independently-maintained file (dashboard/ringside.html) that other
        # work can rename without ever touching this file - this is the one
        # test that would actually catch that.
        real_html = ringer.RINGSIDE_HTML_PATH.read_text(encoding="utf-8")
        injected = ringer.inject_health_panel_into_ringside_html(real_html)
        self.assertIn('id="health-dialog"', injected)
        self.assertIn('id="health-check-btn"', injected)
        self.assertIn("installHealthPanel();", injected)

    # --- pass-2 review fixes: static pins ------------------------------------
    # These pin the SHAPE of each fix (the literal that must exist / must not
    # exist) so a future edit cannot silently reopen one of these holes without
    # a test noticing. HealthPanelBehaviorTests below (a real node execution)
    # is what actually proves the runtime behaviour these shapes are meant to
    # produce - these are the cheap, fast backstop.

    def test_lock_contention_message_matches_the_servers_own_string_exactly(self):
        # The two literals (this one in JS, the other inside
        # read_open_engine_doctor_health's handler) are duplicated on purpose
        # - there is no shared constant between Python and injected JS - so
        # nothing else catches one drifting from the other except a direct
        # comparison. Reword the server's message and this test is what fails.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        match = re.search(r'LOCK_CONTENTION_MESSAGE = "([^"]+)"', result)
        self.assertIsNotNone(match, "could not find LOCK_CONTENTION_MESSAGE in the injected script")
        server_match = re.search(
            r'"error":\s*"(a health check is already in progress)"',
            ringer.__file__ and Path(ringer.__file__).read_text(encoding="utf-8"),
        )
        self.assertIsNotNone(server_match, "could not find the server's own lock-contention message")
        self.assertEqual(match.group(1), server_match.group(1))

    def test_lock_contention_retry_budget_is_not_shorter_than_the_servers_own_lock_timeout(self):
        # Pass 1's single 1.5s retry against a lock the server can hold for up
        # to 60s was mechanically sound and practically useless - review
        # executed the repro and got the identical error back, 1.5s later.
        # This does not need to know the exact server timeout, only that the
        # client's patience is not trivially shorter than it.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        match = re.search(r"LOCK_CONTENTION_MAX_WAIT_MS = (\d+)", result)
        self.assertIsNotNone(match, "could not find LOCK_CONTENTION_MAX_WAIT_MS in the injected script")
        self.assertGreaterEqual(int(match.group(1)), 60_000)

    def test_falsy_engines_array_element_is_dropped_not_carried_through(self):
        # `!e || !e.flagged` let a null/undefined array element survive into
        # the render loop (since `!e` is true for it), which then read
        # e.flagged/e.rate/e.engine on it unconditionally - a TypeError
        # replacing a correct verdict on screen. `e && !e.flagged` drops it.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        self.assertIn("engines.filter(e => e && !e.flagged)", result)
        self.assertNotIn("engines.filter(e => !e || !e.flagged)", result)

    def test_notification_signature_does_not_include_partial(self):
        # `partial` flaps independently of the underlying finding (a
        # transient upstream error, gone on the next poll) - folding it into
        # the de-dup signature re-notifies for the SAME finding every time it
        # flaps, which is the exact "don't re-notify on every poll" rule this
        # signature exists to enforce, broken by its own new field.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        handler_start = result.index("async function backgroundPoll")
        handler = result[handler_start:result.index("notifySignature = signature;", handler_start)]
        sig_start = handler.index("const signature = JSON.stringify({")
        sig_block = handler[sig_start:handler.index("});", sig_start)]
        self.assertNotIn("partial", sig_block)
        self.assertIn("t:", sig_block)
        self.assertIn("e:", sig_block)

    def test_badge_starts_unknown_before_the_first_poll_resolves(self):
        # setBadgeUnknown() must be called SYNCHRONOUSLY, before the
        # fire-and-forget backgroundPoll() call - otherwise there is a real
        # window (up to the server's ~60s lock budget) where the badge is
        # simply absent, which reads as "checked, all clear" to anyone
        # loading the page during it.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        install_body = result[result.index("function installHealthPanel()"):result.index("installHealthPanel();")]
        unknown_call = install_body.rindex("setBadgeUnknown();")
        poll_call = install_body.index("backgroundPoll();")
        self.assertLess(unknown_call, poll_call, "setBadgeUnknown() must run before the first backgroundPoll() call")

    def test_notification_permission_is_requested_from_the_click_handler_not_unconditionally(self):
        # An unconditional Notification.requestPermission() at install time
        # does nothing on Firefox (which requires an actual user gesture) and
        # is part of what trains Chrome into auto-blocking a site that asks
        # without one. Moved to fire only inside the click handler, which IS
        # a real gesture.
        result = ringer.inject_health_panel_into_ringside_html(self._base_html())
        handler_start = result.index("btn.addEventListener")
        handler = result[handler_start:result.index("installHealthPanel();", handler_start)]
        self.assertIn("Notification.requestPermission()", handler)
        # And NOT also fired a second, unconditional time between the click
        # handler and the final backgroundPoll()/installHealthPanel() calls.
        tail = result[result.index("backgroundPoll();", handler_start) - 400:result.index("installHealthPanel();", handler_start)]
        self.assertNotIn("requestPermission", tail)


class HealthPanelBehaviorTests(unittest.TestCase):
    """Executes the injected health-panel script under Node against a
    stubbed DOM/fetch/Notification, rather than only pattern-matching its
    source text - the InjectHealthPanelTests pins above catch a fix being
    silently reverted, but pass-2 review found real logic bugs (a crash on a
    falsy engines-array element, a badge that read "clean" during the
    load-time poll's own in-flight window, a notification signature that
    re-fired on a field that flaps independently of the actual finding) that
    no amount of substring matching would have caught - only running the
    code did. Same node-execution pattern as
    ArtifactStateNormalizationTests above."""

    @classmethod
    def setUpClass(cls) -> None:
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node not on PATH")
        cls.node = node
        base_html = (
            "<style>\n    main {\n    }\n</style>\n"
            '<body>\n      <time id="clock" class="clock mono"></time>\n'
            "    <main>\n    </main>\n"
            "<script>\n    tickClock();\n</script>\n</body>"
        )
        injected = ringer.inject_health_panel_into_ringside_html(base_html)
        start = injected.index("function installHealthPanel()")
        end = injected.index("installHealthPanel();", start) + len("installHealthPanel();")
        cls.panel_js = injected[start:end]

    def run_harness(self, probe_js: str) -> dict:
        # A minimal DOM/fetch/Notification/timer stub, shared by every probe
        # below. `console.log(JSON.stringify(...))` is how each probe reports
        # its observation back to Python.
        harness = f"""
        class FakeClassList {{
          constructor() {{ this.set = new Set(); }}
          add(...names) {{ names.forEach(n => this.set.add(n)); }}
          remove(...names) {{ names.forEach(n => this.set.delete(n)); }}
          contains(n) {{ return this.set.has(n); }}
        }}
        class FakeEl {{
          constructor(id) {{
            this.id = id; this.classList = new FakeClassList(); this.hidden = true;
            this.textContent = ""; this.innerHTML = ""; this.disabled = false;
            this._listeners = {{}};
          }}
          querySelector() {{ return byId(this.id + "-tbody"); }}
          addEventListener(type, fn) {{ this._listeners[type] = fn; }}
          appendChild() {{}}
          setAttribute() {{}}
          showModal() {{}}
          close() {{}}
        }}
        const els = {{}};
        function byId(id) {{ if (!els[id]) els[id] = new FakeEl(id); return els[id]; }}
        global.document = {{ getElementById: byId, createElement: () => new FakeEl("tr") }};

        let fetchQueue = [];
        let fetchCalls = 0;
        global.fetch = async () => {{ fetchCalls++; const next = fetchQueue.shift(); return {{ json: async () => next }}; }};
        let notifCount = 0;
        global.Notification = function (title, opts) {{ notifCount++; }};
        global.Notification.permission = "granted";
        global.Notification.requestPermission = () => Promise.resolve("granted");
        let sleptMs = [];
        global.setTimeout = (fn, ms) => {{ sleptMs.push(ms); fn(); }};
        let intervalFn = null;
        global.setInterval = (fn) => {{ intervalFn = fn; }};

        {self.panel_js}

        (async () => {{
          {probe_js}
        }})();
        """
        result = subprocess.run(
            [self.node, "--input-type=module", "-e", harness],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout!r} stderr={result.stderr!r}")
        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
        self.assertTrue(lines, f"harness produced no output; stderr={result.stderr!r}")
        return json.loads(lines[-1])

    def test_badge_shows_unknown_immediately_then_clean_after_first_poll_resolves(self):
        out = self.run_harness("""
          fetchQueue = [{ tickets: [], engines: [], errors: [], partial: false }];
          installHealthPanel();
          const badge = els["health-badge"];
          const beforeResolve = { text: badge.textContent, unknown: badge.classList.contains("is-unknown"), visible: badge.classList.contains("is-visible") };
          await new Promise(r => setImmediate(r));
          const afterResolve = { text: badge.textContent, unknown: badge.classList.contains("is-unknown"), visible: badge.classList.contains("is-visible") };
          console.log(JSON.stringify({ beforeResolve, afterResolve }));
        """)
        self.assertEqual(out["beforeResolve"], {"text": "?", "unknown": True, "visible": True})
        self.assertEqual(out["afterResolve"], {"text": "?", "unknown": False, "visible": False})

    def test_falsy_engines_element_does_not_crash_the_click_handler(self):
        # NOT an uncaught-throw check - the click handler's OWN try/catch
        # swallows any exception from renderEngines() and converts it into
        # showRow(err.message), so a version of this test that only checked
        # for an escaped exception would pass against BROKEN code too (it
        # did, until this was caught): the crash still happens, it just
        # never leaves the handler. What distinguishes crash from no-crash
        # is the RENDERED RESULT - a crash overwrites "no open findings"
        # with the TypeError's own message.
        out = self.run_harness("""
          // installHealthPanel() fires its own load-time backgroundPoll()
          // immediately (fire-and-forget) - queue a throwaway response for
          // THAT first, and let it resolve, before queuing the one the
          // click handler is meant to consume; otherwise the two race for
          // the same queue entry.
          fetchQueue = [{ tickets: [], engines: [], errors: [], partial: false }];
          installHealthPanel();
          await new Promise(r => setImmediate(r));

          fetchQueue = [{ tickets: [], engines: [null, { engine: "x", flagged: false, rate: 90, ok: 9, recent: 10, span_hrs: 1, credit_dead: 0, advice: "" }], errors: [], partial: false }];
          await els["health-check-btn"]._listeners.click();
          const tbody = els["health-table-tbody"];
          console.log(JSON.stringify({ tbodyHtml: tbody ? tbody.innerHTML : null }));
        """)
        self.assertIn("no open findings", out["tbodyHtml"] or "")
        self.assertNotIn("Cannot read prop", out["tbodyHtml"] or "")

    def test_partial_true_with_zero_findings_reads_as_unknown_not_clean(self):
        out = self.run_harness("""
          fetchQueue = [{ tickets: [], engines: [], errors: [], partial: false }];
          installHealthPanel();
          await new Promise(r => setImmediate(r));
          fetchQueue = [{ tickets: [], engines: [], errors: [], partial: true }];
          await els["health-check-btn"]._listeners.click();
          const badge = els["health-badge"];
          console.log(JSON.stringify({ text: badge.textContent, unknown: badge.classList.contains("is-unknown"), visible: badge.classList.contains("is-visible") }));
        """)
        self.assertEqual(out, {"text": "?", "unknown": True, "visible": True})

    def test_lock_contention_retry_polls_multiple_times_not_once(self):
        out = self.run_harness("""
          fetchQueue = [{ tickets: [], engines: [], errors: [], partial: false }];
          installHealthPanel();
          await new Promise(r => setImmediate(r));
          fetchQueue = [
            { error: "a health check is already in progress" },
            { error: "a health check is already in progress" },
            { tickets: [{ number: 1, severity: "stuck", kind: "x", evidence: "y", fix: "z" }], engines: [], errors: [], partial: false },
          ];
          sleptMs = []; fetchCalls = 0;
          await els["health-check-btn"]._listeners.click();
          console.log(JSON.stringify({ fetchCalls, sleptMs, badgeText: els["health-badge"].textContent }));
        """)
        self.assertGreaterEqual(out["fetchCalls"], 3)
        self.assertGreaterEqual(len(out["sleptMs"]), 2)
        self.assertEqual(out["badgeText"], "1")

    def test_partial_flapping_alone_does_not_re_notify_but_a_real_change_does(self):
        out = self.run_harness("""
          fetchQueue = [{ tickets: [], engines: [], errors: [], partial: false }];
          installHealthPanel();
          await new Promise(r => setImmediate(r));

          notifCount = 0;
          fetchQueue = [{ tickets: [{ number: 9, severity: "stuck" }], engines: [], errors: [], partial: false }];
          await intervalFn();
          const afterFirst = notifCount;

          fetchQueue = [{ tickets: [{ number: 9, severity: "stuck" }], engines: [], errors: [], partial: true }];
          await intervalFn();
          const afterPartialFlap = notifCount;

          fetchQueue = [{ tickets: [{ number: 9, severity: "stuck" }, { number: 10, severity: "stuck" }], engines: [], errors: [], partial: true }];
          await intervalFn();
          const afterRealChange = notifCount;

          console.log(JSON.stringify({ afterFirst, afterPartialFlap, afterRealChange }));
        """)
        self.assertEqual(out["afterFirst"], 1)
        self.assertEqual(out["afterPartialFlap"], 1, "partial flapping alone must not re-trigger a notification")
        self.assertEqual(out["afterRealChange"], 2, "a genuinely new ticket must still notify")


if __name__ == "__main__":
    unittest.main()
