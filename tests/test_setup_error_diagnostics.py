#!/usr/bin/env python3
"""Pre-spawn setup failures must say what happened and how to fix it.

Observed in the field (2026-07-14): failed tasks keep their worktrees (by
design, for post-mortems), and a follow-up run with the same run_name then
died at 0.0s with verdict ERROR, an empty log, empty check output, and no
message anywhere naming the collision. A full diagnosis cycle later:
`git worktree list` showed the stale taskdir.

These tests pin the diagnostics: the collision message names the exact
unblocking command, the reason reaches the worker log and the run-state
record, and the summary lists setup failures explicitly.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SPEC = importlib.util.spec_from_file_location("ringer_module", ROOT / "ringer.py")
assert SPEC is not None and SPEC.loader is not None
ringer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ringer
SPEC.loader.exec_module(ringer)


def toml_string(value: object) -> str:
    return json.dumps(str(value))


def init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    for args in (
        ["git", "-C", str(path), "init", "--quiet"],
        ["git", "-C", str(path), "commit", "--allow-empty", "--quiet", "-m", "init"],
    ):
        subprocess.run(args, check=True, env=env, capture_output=True)


class SetupErrorDiagnosticsTests(unittest.TestCase):
    def run_with_stale_taskdir(self, *, registered_worktree: bool) -> tuple[str, Path, Path, Path, Path]:
        with tempfile.TemporaryDirectory() as temp_root:
            root = Path(temp_root)
            home = root / "home"
            ringer_home = root / "ringer-home"
            state_dir = root / "state"
            workdir = root / "work"
            repo = root / "repo"
            config_path = root / "config.toml"
            manifest_path = root / "manifest.json"

            home.mkdir()
            ringer_home.mkdir()
            init_git_repo(repo)

            # Simulate what a previous failed run leaves behind: either a real
            # registered worktree (the field case) or a plain directory.
            stale_taskdir = workdir / "stale-task"
            if registered_worktree:
                stale_taskdir.parent.mkdir(parents=True)
                subprocess.run(
                    ["git", "-C", str(repo), "worktree", "add", "--quiet", str(stale_taskdir)],
                    check=True,
                    capture_output=True,
                )
            else:
                stale_taskdir.mkdir(parents=True)

            config_path.write_text(
                "\n".join(
                    [
                        f"state_dir = {toml_string(state_dir)}",
                        "",
                        "[eval]",
                        'backend = "jsonl"',
                        f"jsonl_path = {toml_string(root / 'runs.jsonl')}",
                        "",
                        "[artifact]",
                        "enabled = false",
                        "",
                        "[engines.mock]",
                        f"bin = {toml_string(sys.executable)}",
                        "args_template = [",
                        f"  {toml_string(ROOT / 'engines' / 'mock_worker.py')},",
                        '  "{spec}",',
                        "]",
                        "sandbox_args = []",
                        "full_access_args = []",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            manifest_path.write_text(
                json.dumps(
                    {
                        "run_name": "setup-error-test",
                        "workdir": str(workdir),
                        "max_parallel": 1,
                        "worktrees": True,
                        "repo": str(repo),
                        "tasks": [
                            {
                                "key": "stale-task",
                                "engine": "mock",
                                "spec": (
                                    "You are the deterministic mock worker. This spec "
                                    "would succeed if the worker ran — the point of the "
                                    "test is that setup fails first.\n"
                                    "MOCK_FILE: hello.txt\n"
                                    "hello\n"
                                    "MOCK_END"
                                ),
                                "check": (
                                    "grep -q hello hello.txt || "
                                    "{ echo FAIL: hello.txt missing; exit 1; }"
                                ),
                                "expect_files": ["hello.txt"],
                            }
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["USERPROFILE"] = str(home)
            env["RINGER_HOME"] = str(ringer_home)
            env["XDG_CONFIG_HOME"] = str(root / "xdg-config")
            env["RINGER_NO_SELF_UPDATE"] = "1"

            proc = subprocess.run(
                [
                    sys.executable,
                    "ringer.py",
                    "run",
                    str(manifest_path),
                    "--config",
                    str(config_path),
                    "--no-dashboard",
                    "--identity",
                    "setup-error-test",
                ],
                cwd=ROOT,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=30,
            )

            combined_output = proc.stdout + proc.stderr
            expected_reason = (
                "worktree taskdir already exists"
                if registered_worktree
                else "taskdir already exists but is not a registered git worktree"
            )

            # Verdict ERROR as before — but no longer naked.
            self.assertRegex(
                combined_output,
                re.compile(r"^stale-task\s+fail\s+ERROR\s+1\s+", re.MULTILINE),
                combined_output,
            )

            # The summary lists the setup failure explicitly.
            self.assertIn(
                "setup failures (no worker was spawned):", combined_output
            )
            self.assertIn(expected_reason, combined_output)

            # The reason reaches the worker log, where post-mortems look first.
            worker_log_candidates = list(workdir.rglob("*.log"))
            self.assertTrue(worker_log_candidates, "no worker log written")
            logged = "".join(
                p.read_text(encoding="utf-8") for p in worker_log_candidates
            )
            self.assertIn(
                "task setup failed before any worker could spawn", logged
            )

            # The run-state record carries setup_error for the HUD/post-mortem.
            state_files = [
                p
                for p in state_dir.rglob("*.json")
                if "stale-task" in p.read_text(encoding="utf-8", errors="replace")
            ]
            self.assertTrue(state_files, "no run state file mentions the task")
            found_setup_error = False
            for state_file in state_files:
                data = json.loads(state_file.read_text(encoding="utf-8"))
                tasks = data.get("tasks") if isinstance(data, dict) else None
                for task in tasks or []:
                    if task.get("key") == "stale-task" and expected_reason in (
                        task.get("setup_error") or ""
                    ):
                        found_setup_error = True
            self.assertTrue(
                found_setup_error,
                f"setup_error missing from run state: {state_files}",
            )

            return (
                combined_output,
                stale_taskdir.resolve(),
                workdir.resolve(),
                state_dir.resolve(),
                repo.resolve(),
            )

    def test_stale_registered_worktree_names_the_exact_remove_command(self) -> None:
        combined_output, stale_taskdir, _, _, repo = self.run_with_stale_taskdir(
            registered_worktree=True
        )
        # The command must be paste-safe from anywhere: repo-qualified and
        # pointing at the resolved taskdir.
        self.assertIn(
            f"git -C {repo} worktree remove --force {stale_taskdir}",
            combined_output,
        )

    def test_remove_command_quotes_paths_with_spaces_for_the_platform_shell(self) -> None:
        # The helper reads os.name at call time, so both branches run on any host.
        spaced = r"C:\Users\a b\repo"
        with unittest.mock.patch.object(ringer.os, "name", "nt"):
            self.assertEqual(f'"{spaced}"', ringer.quote_shell_arg(spaced))
            self.assertEqual(r"C:\plain\path", ringer.quote_shell_arg(r"C:\plain\path"))
        with unittest.mock.patch.object(ringer.os, "name", "posix"):
            self.assertEqual("'/tmp/a b/repo'", ringer.quote_shell_arg("/tmp/a b/repo"))
            self.assertEqual("/tmp/plain", ringer.quote_shell_arg("/tmp/plain"))

    def test_windows_quoting_wraps_shell_metacharacters_not_only_whitespace(self) -> None:
        # list2cmdline quotes only on whitespace; cmd.exe and PowerShell split
        # bare & ; ( ) and PowerShell treats ' and , specially.
        with unittest.mock.patch.object(ringer.os, "name", "nt"):
            for arg in (r"C:\tmp\R&D\repo", r"C:\tmp\a;b\repo", r"C:\tmp\v(1)\repo",
                        r"C:\Users\O'Brien\repo", r"C:\tmp\a,b\repo", "a|b", "a<b>c"):
                self.assertEqual(f'"{arg}"', ringer.quote_shell_arg(arg), arg)
            self.assertEqual('""', ringer.quote_shell_arg(""))
            # list2cmdline's rules: \" for an embedded quote, and backslashes
            # before a quote (including the closing one) are doubled.
            self.assertEqual(r'"say \"hi\""', ringer.quote_shell_arg('say "hi"'))
            self.assertEqual('"C:\\a&b\\\\"', ringer.quote_shell_arg("C:\\a&b\\"))
            self.assertEqual(r"--dir=C:\plain-path_1.2/x+y", ringer.quote_shell_arg(r"--dir=C:\plain-path_1.2/x+y"))

    def test_prune_hint_quotes_repo_path_for_the_platform_shell(self) -> None:
        import asyncio
        import contextlib
        import io
        import types

        spaced = "/tmp/a b/repo"

        class FakeProc:
            def __init__(self, returncode: int) -> None:
                self.returncode = returncode

            async def communicate(self) -> tuple[bytes, None]:
                return b"", None

        async def fake_exec(*args: str, **kwargs: object) -> FakeProc:
            # `worktree add` succeeds, `worktree remove` fails -> leaked worktree.
            return FakeProc(1 if "remove" in args else 0)

        class FakeVerifier:
            async def verify(self, task: object, taskdir: Path) -> object:
                return types.SimpleNamespace(
                    ok=True, check_returncode=0, check_timed_out=False, raw_output_excerpt=""
                )

        manifest = types.SimpleNamespace(
            worktrees=True, repo=spaced, tasks=[types.SimpleNamespace(key="t1")]
        )

        # os.name cannot be patched around a whole run_baseline (pathlib reads
        # it too), so pin the routing through the shared quoting helper; the
        # per-platform output is pinned by the quote_shell_arg test above.
        buffer = io.StringIO()
        with unittest.mock.patch.object(ringer, "quote_shell_arg", lambda arg: f"<Q:{arg}>"), \
                unittest.mock.patch.object(ringer, "Verifier", FakeVerifier), \
                unittest.mock.patch.object(ringer.asyncio, "create_subprocess_exec", fake_exec), \
                contextlib.redirect_stdout(buffer):
            asyncio.run(ringer.run_baseline(manifest, config=None))
        self.assertIn(f"git -C <Q:{spaced}> worktree prune", buffer.getvalue())

    def test_display_command_quotes_args_for_the_platform_shell(self) -> None:
        parts = ["tool", "/tmp/a b/file", "plain"]
        with unittest.mock.patch.object(ringer.os, "name", "nt"):
            self.assertEqual('tool "/tmp/a b/file" plain', ringer.shell_command_for_display(parts))
        with unittest.mock.patch.object(ringer.os, "name", "posix"):
            self.assertEqual("tool '/tmp/a b/file' plain", ringer.shell_command_for_display(parts))

    def test_plain_directory_collision_does_not_claim_a_worktree_command(self) -> None:
        combined_output, _, _, _, _ = self.run_with_stale_taskdir(
            registered_worktree=False
        )
        # `git worktree remove` would fail on a plain directory — never
        # print a recovery command that does not work.
        self.assertNotIn("git worktree remove", combined_output)
        self.assertIn("move or delete it, then re-run", combined_output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
