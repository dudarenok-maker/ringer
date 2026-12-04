#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class AgentInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.ringer_home = Path(self.tmp.name) / "ringer-home"
        self.home.mkdir()

    def run_cli(self, *args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["USERPROFILE"] = str(self.home)
        env["RINGER_HOME"] = str(self.ringer_home)
        return subprocess.run(
            [sys.executable, str(ROOT / "ringer.py"), *args],
            cwd=str(cwd),
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def read_settings(self, root: Path | None = None) -> dict[str, object]:
        base = self.home if root is None else root
        return json.loads((base / ".claude" / "settings.json").read_text(encoding="utf-8"))

    def ringer_handlers(self, settings: dict[str, object]) -> list[dict[str, object]]:
        handlers: list[dict[str, object]] = []
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict):
            return handlers
        for groups in hooks.values():
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for handler in group.get("hooks", []):
                    if isinstance(handler, dict) and "ringer_nudge.py" in str(handler.get("command", "")):
                        handlers.append(handler)
        return handlers

    def test_fresh_install_creates_skill_copy_and_hook_entries(self) -> None:
        result = self.run_cli("install-agent")
        self.assertEqual(0, result.returncode, result.stderr)

        skill = self.home / ".claude" / "skills" / "ringer" / "SKILL.md"
        self.assertTrue(skill.exists())
        self.assertEqual((ROOT / ".claude" / "skills" / "ringer" / "SKILL.md").read_text(), skill.read_text())

        settings = self.read_settings()
        hooks = settings["hooks"]
        self.assertIsInstance(hooks, dict)
        self.assertEqual("Bash", hooks["PreToolUse"][0]["matcher"])
        self.assertEqual("command", hooks["PreToolUse"][0]["hooks"][0]["type"])
        self.assertIn("ringer_nudge.py", hooks["PreToolUse"][0]["hooks"][0]["command"])
        self.assertTrue(hooks["PreToolUse"][0]["hooks"][0]["command"].endswith(" pre-bash"))
        self.assertEqual("Edit|Write", hooks["PostToolUse"][0]["matcher"])
        self.assertIn("ringer_nudge.py", hooks["PostToolUse"][0]["hooks"][0]["command"])
        self.assertTrue(hooks["PostToolUse"][0]["hooks"][0]["command"].endswith(" post-edit"))

    def test_second_install_is_idempotent(self) -> None:
        first = self.run_cli("install-agent")
        self.assertEqual(0, first.returncode, first.stderr)
        settings_before = self.read_settings()

        second = self.run_cli("install-agent")
        self.assertEqual(0, second.returncode, second.stderr)
        settings_after = self.read_settings()

        self.assertEqual(settings_before, settings_after)
        self.assertEqual(2, len(self.ringer_handlers(settings_after)))

    def test_install_preserves_unrelated_hooks_and_settings_keys(self) -> None:
        claude = self.home / ".claude"
        claude.mkdir()
        settings_path = claude / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "theme": "dark",
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "echo unrelated",
                                    }
                                ],
                            }
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )

        result = self.run_cli("install-agent")
        self.assertEqual(0, result.returncode, result.stderr)

        settings = self.read_settings()
        self.assertEqual("dark", settings["theme"])
        pre_groups = settings["hooks"]["PreToolUse"]
        commands = [handler["command"] for group in pre_groups for handler in group["hooks"]]
        self.assertIn("echo unrelated", commands)
        self.assertEqual(1, len(list(claude.glob("settings.json.bak-*"))))

    def test_uninstall_removes_only_ringer_entries_and_skill_dir(self) -> None:
        install = self.run_cli("install-agent")
        self.assertEqual(0, install.returncode, install.stderr)
        settings_path = self.home / ".claude" / "settings.json"
        settings = self.read_settings()
        settings["hooks"]["PreToolUse"].append(
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "command": "echo keep-me",
                    }
                ],
            }
        )
        settings["custom"] = {"keep": True}
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")

        uninstall = self.run_cli("uninstall-agent")
        self.assertEqual(0, uninstall.returncode, uninstall.stderr)

        after = self.read_settings()
        self.assertEqual({"keep": True}, after["custom"])
        self.assertEqual([], self.ringer_handlers(after))
        kept = [
            handler["command"]
            for group in after["hooks"]["PreToolUse"]
            for handler in group["hooks"]
        ]
        self.assertEqual(["echo keep-me"], kept)
        self.assertFalse((self.home / ".claude" / "skills" / "ringer").exists())

    def test_project_variant_writes_under_temp_cwd(self) -> None:
        project = Path(self.tmp.name) / "project"
        project.mkdir()

        install = self.run_cli("install-agent", "--project", cwd=project)
        self.assertEqual(0, install.returncode, install.stderr)
        self.assertTrue((project / ".claude" / "skills" / "ringer" / "SKILL.md").exists())
        self.assertTrue((project / ".claude" / "settings.json").exists())
        self.assertFalse((self.home / ".claude").exists())

        uninstall = self.run_cli("uninstall-agent", "--project", cwd=project)
        self.assertEqual(0, uninstall.returncode, uninstall.stderr)
        self.assertFalse((project / ".claude" / "skills" / "ringer").exists())
        settings = self.read_settings(project)
        self.assertEqual([], self.ringer_handlers(settings))


class HookCommandShapeTests(unittest.TestCase):
    def import_ringer(self):
        sys.path.insert(0, str(ROOT))
        try:
            import ringer
        finally:
            sys.path.remove(str(ROOT))
        return ringer

    def test_windows_uses_the_running_interpreter_with_quoted_forward_slash_paths(self) -> None:
        from pathlib import PureWindowsPath
        from unittest import mock

        ringer = self.import_ringer()
        fake_root = PureWindowsPath(r"C:\Users\A User\Ringer Tool")
        fake_python = r"C:\Program Files\Python312\python.exe"
        with mock.patch.object(ringer.os, "name", "nt"), \
                mock.patch.object(ringer, "repo_root", return_value=fake_root), \
                mock.patch.object(ringer.sys, "executable", fake_python):
            command = ringer.ringer_hook_command("pre-bash")
        self.assertEqual(
            '"C:/Program Files/Python312/python.exe" '
            '"C:/Users/A User/Ringer Tool/hooks/ringer_nudge.py" pre-bash',
            command,
        )
        self.assertTrue(ringer.hook_command_contains({"command": command}))

    def test_posix_keeps_the_python3_command_unchanged(self) -> None:
        from pathlib import PurePosixPath
        from unittest import mock

        ringer = self.import_ringer()
        with mock.patch.object(ringer.os, "name", "posix"), \
                mock.patch.object(ringer, "repo_root", return_value=PurePosixPath("/opt/my ringer")):
            command = ringer.ringer_hook_command("post-edit")
        self.assertEqual("python3 '/opt/my ringer/hooks/ringer_nudge.py' post-edit", command)

    def test_old_python3_entry_is_still_recognised(self) -> None:
        ringer = self.import_ringer()
        old = {"command": "python3 /x/hooks/ringer_nudge.py pre-bash"}
        self.assertTrue(ringer.hook_command_contains(old))

    def test_windows_escapes_bash_special_characters_in_paths(self) -> None:
        from pathlib import PureWindowsPath
        from unittest import mock

        ringer = self.import_ringer()
        fake_root = PureWindowsPath(r"C:\work\$HOME`id`\ringer")
        fake_python = r"C:\Py$X\python.exe"
        with mock.patch.object(ringer.os, "name", "nt"), \
                mock.patch.object(ringer, "repo_root", return_value=fake_root), \
                mock.patch.object(ringer.sys, "executable", fake_python):
            command = ringer.ringer_hook_command("pre-bash")
        self.assertEqual(
            '"C:/Py\\$X/python.exe" '
            '"C:/work/\\$HOME\\`id\\`/ringer/hooks/ringer_nudge.py" pre-bash',
            command,
        )
        self.assertTrue(ringer.hook_command_contains({"command": command}))

    def find_bash(self) -> str:
        import shutil

        # Claude Code's own Git Bash first: a bash on PATH is often WSL's
        # C:\Windows\System32\bash.exe, which cannot run a "C:/..." interpreter.
        candidates = [os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")]
        git = shutil.which("git")
        if git:
            candidates += [str(parent / "bin" / "bash.exe") for parent in Path(git).parents[:3]]
        path_bash = shutil.which("bash")
        if path_bash and Path(path_bash).parent.name.lower() != "system32":
            candidates.append(path_bash)
        bash = next((c for c in candidates if c and Path(c).is_file()), None)
        if bash is None:
            self.skipTest("no bash on PATH")
        return bash

    @unittest.skipUnless(sys.platform == "win32", "runs the Windows command shape")
    def test_windows_command_launches_the_hook_through_bash(self) -> None:
        bash = self.find_bash()
        ringer = self.import_ringer()
        command = ringer.ringer_hook_command("pre-bash")
        payload = json.dumps({"tool_input": {"command": "ls"}})
        proc = subprocess.run(
            [bash, "-c", command],
            input=payload,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertNotIn("not found", proc.stderr)

    @unittest.skipUnless(sys.platform == "win32", "runs the Windows command shape")
    def test_windows_command_launches_the_hook_from_a_dollar_directory(self) -> None:
        import shutil
        from unittest import mock

        bash = self.find_bash()
        ringer = self.import_ringer()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "$HOME" / "ringer"
            (repo / "hooks").mkdir(parents=True)
            shutil.copy2(ROOT / "hooks" / "ringer_nudge.py", repo / "hooks" / "ringer_nudge.py")
            with mock.patch.object(ringer, "repo_root", return_value=repo):
                command = ringer.ringer_hook_command("pre-bash")
            payload = json.dumps({"tool_input": {"command": "ls"}})
            proc = subprocess.run(
                [bash, "-c", command],
                input=payload,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertNotIn("No such file", proc.stderr)
        self.assertNotIn("can't open file", proc.stderr)


class MergeRingerHookTests(unittest.TestCase):
    NEW = '"C:/py/python.exe" "C:/r/hooks/ringer_nudge.py" pre-bash'
    OLD = "python3 'C:/r/hooks/ringer_nudge.py' pre-bash"

    def import_ringer(self):
        sys.path.insert(0, str(ROOT))
        try:
            import ringer
        finally:
            sys.path.remove(str(ROOT))
        return ringer

    def test_stale_command_is_rewritten_in_place_and_reports_a_change(self) -> None:
        ringer = self.import_ringer()
        settings = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "extra": 1,
                        "hooks": [
                            {"type": "command", "command": "echo keep"},
                            {"type": "command", "command": self.OLD, "timeout": 5},
                        ],
                    }
                ]
            }
        }
        self.assertTrue(ringer.merge_ringer_hook(settings, "PreToolUse", "Bash", self.NEW))
        groups = settings["hooks"]["PreToolUse"]
        self.assertEqual(1, len(groups))
        self.assertEqual(1, groups[0]["extra"])
        self.assertEqual(
            [
                {"type": "command", "command": "echo keep"},
                {"type": "command", "command": self.NEW, "timeout": 5},
            ],
            groups[0]["hooks"],
        )
        self.assertFalse(ringer.merge_ringer_hook(settings, "PreToolUse", "Bash", self.NEW))

    def test_fresh_settings_get_the_entry_appended(self) -> None:
        ringer = self.import_ringer()
        settings: dict = {}
        self.assertTrue(ringer.merge_ringer_hook(settings, "PreToolUse", "Bash", self.NEW))
        self.assertEqual(
            [{"matcher": "Bash", "hooks": [{"type": "command", "command": self.NEW}]}],
            settings["hooks"]["PreToolUse"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
