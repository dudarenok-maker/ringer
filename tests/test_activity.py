from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
import ringer_activity  # noqa: E402
from open_engine_isolation import setUpModule  # noqa: E402,F401

TASKDIR = "C:\\work\\.ringer\\task_1"
SESSION = "11111111-aaaa"


def at(time: str) -> str:
    return f"2026-12-28T{time}.000Z"


def epoch(time: str) -> float:
    return datetime.fromisoformat(f"2026-12-28T{time}+00:00").timestamp()


def rec(kind: str, ts: str, *blocks: object, **extra: object) -> str:
    message = {"role": kind, "content": list(blocks), "stop_reason": extra.pop("stop_reason", None)}
    record = {"type": kind, "timestamp": at(ts), "uuid": f"u-{ts}", "message": message, **extra}
    return json.dumps(record) + "\n"


def call(step_id: str, name: str, **tool_input: object) -> dict:
    return {"type": "tool_use", "id": step_id, "name": name, "input": tool_input}


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def result_for(step_id: str, content: object = "done", *, ts: str = "21:20:11", is_error: bool = False) -> str:
    block = {"type": "tool_result", "tool_use_id": step_id, "content": content, "is_error": is_error}
    return rec("user", ts, block)


BASH = rec("assistant", "21:20:09", call("t1", "Bash", command="npm run typecheck", description="Typecheck"))
ASYNC_LAUNCH = [{"type": "text", "text": "Async agent launched successfully.\nagentId: aa"}]
MOVED = "Command did not complete within its 600s timeout and was moved to the background (ID: b1). Output: x"
STARTED = "Command running in background with ID: b1. Output is being written to: x"


def notice(status: str, task_id: str = "b1") -> str:
    return (f"<task-notification>\n<task-id>{task_id}</task-id>\n<status>{status}</status>\n"
            "<summary>Background command ended</summary>\n</task-notification>")


def notice_records(status: str, ts: str) -> dict[str, str]:
    """The three shapes a completion notice takes in a transcript."""
    body = notice(status)
    user = {"type": "user", "timestamp": at(ts), "origin": {"kind": "task-notification"},
            "message": {"role": "user", "content": body}}
    queued = {"type": "queue-operation", "operation": "enqueue", "timestamp": at(ts), "content": body}
    attached = {"type": "attachment", "timestamp": at(ts), "attachment": {
        "type": "queued_command", "commandMode": "task-notification", "prompt": body}}
    return {name: json.dumps(record) + "\n"
            for name, record in (("user", user), ("queue", queued), ("attachment", attached))}


class ActivityTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.projects = Path(tmp.name)
        self.folder = ringer_activity.transcript_dir(TASKDIR, self.projects)
        self.folder.mkdir()
        self.main = self.folder / f"{SESSION}.jsonl"
        self.subagents = self.folder / SESSION / "subagents"
        self.store = ringer_activity.ActivityStore(self.projects)

    def append(self, data: str, path: Path | None = None) -> None:
        with (path or self.main).open("ab") as handle:
            handle.write(data.encode("utf-8"))

    def steps(self, **kwargs: str) -> list[dict]:
        return self.store.steps(TASKDIR, **kwargs)["steps"]

    def step(self, step_id: str, **kwargs: str) -> dict:
        return {s["id"]: s for s in self.steps(**kwargs)}[step_id]

    def subagent(self, agent: str, tool_use_id: str, *records: str, **meta: object) -> Path:
        self.subagents.mkdir(parents=True, exist_ok=True)
        path = self.subagents / f"agent-{agent}.jsonl"
        self.append("".join(records), path)
        path.with_suffix(".meta.json").write_text(
            json.dumps({"toolUseId": tool_use_id, **meta}), encoding="utf-8"
        )
        return path

    def finish_subagent(self, agent: str) -> None:
        meta = self.subagents / f"agent-{agent}.meta.json"
        data = json.loads(meta.read_text(encoding="utf-8"))
        meta.write_text(json.dumps({**data, "finished": True}), encoding="utf-8")

    def launch_background_agent(self) -> Path:
        self.append(rec("assistant", "21:20:00", call("t2", "Agent", description="Review", prompt="p")))
        self.append(result_for("t2", ASYNC_LAUNCH, ts="21:20:01"))
        return self.subagent("aa", "t2", rec("assistant", "21:21:00", call("s1", "Read", file_path="a.py")))

    def backgrounded(self, content: str = STARTED, task_id: str | None = "b1") -> None:
        extra = {"toolUseResult": {"backgroundTaskId": task_id}} if task_id else {}
        block = {"type": "tool_result", "tool_use_id": "t1", "content": content, "is_error": False}
        self.append(BASH + rec("user", "21:20:10", block, **extra))

    def outcome(self) -> tuple[str, float | None]:
        s = self.step("t1")
        return s["status"], s["duration_s"]

    def test_a_backgrounded_command_is_not_shown_as_finished(self) -> None:
        for content, task_id in ((STARTED, "b1"), (MOVED, "b1"), (STARTED, None), (MOVED, None),
                                 ("[hook] moved to the background by request", "b1"),
                                 ("Command was moved to the background (ID: b1) after running for 180s. x", None),
                                 ("Command was moved to the background (ID: b1) so that a message x", None)):
            with self.subTest(content=content[:30], task_id=task_id):
                self.main.unlink(missing_ok=True)
                self.backgrounded(content, task_id)
                self.assertEqual(("background", None), self.outcome())

    def test_output_that_only_quotes_the_launch_message_is_not_background(self) -> None:
        self.append(BASH + result_for("t1", "log:\n" + STARTED))
        self.assertEqual("ok", self.step("t1")["status"])

    def test_a_completion_notice_settles_a_background_command(self) -> None:
        for status, expected in (("completed", ("ok", 61.0)), ("failed", ("failed", 61.0)),
                                 ("killed", ("stopped", 61.0)), ("stopped", ("stopped", None)),
                                 ("surprise", ("background", None))):
            for shape, record in notice_records(status, "21:21:10").items():
                with self.subTest(status=status, shape=shape):
                    self.main.unlink(missing_ok=True)
                    self.backgrounded()
                    cursor = self.store.steps(TASKDIR)["cursor"]
                    self.append(record)
                    changed = self.steps(since=cursor)
                    if status != "surprise":
                        self.assertEqual(["t1"], [s["id"] for s in changed])
                    self.assertEqual(expected, self.outcome())

    def test_the_first_notice_wins_and_others_tasks_notices_are_ignored(self) -> None:
        self.backgrounded()
        self.append(rec("user", "21:20:30", text(notice("failed"))))  # typed text, not a notice
        other = notice_records("failed", "21:20:40")["queue"].replace("<task-id>b1<", "<task-id>b2<")
        self.append(other)
        self.assertEqual(("background", None), self.outcome())
        self.append(notice_records("completed", "21:21:10")["queue"])
        self.append(notice_records("stopped", "21:25:10")["user"])
        self.assertEqual(("ok", 61.0), self.outcome())

    def test_a_notice_written_before_the_launch_result_still_settles_it(self) -> None:
        self.append(BASH + notice_records("failed", "21:20:10")["queue"])
        block = {"type": "tool_result", "tool_use_id": "t1", "content": STARTED, "is_error": False}
        self.append(rec("user", "21:20:11", block, toolUseResult={"backgroundTaskId": "b1"}))
        self.assertEqual(("failed", 1.0), self.outcome())

    def test_a_moved_command_without_the_field_is_settled_by_its_notice(self) -> None:
        self.backgrounded("Command was moved to the background (ID: b1) after running for 180s.", None)
        self.append(notice_records("failed", "21:29:09")["queue"])
        self.assertEqual(("failed", 540.0), self.outcome())

    # 5: a background subagent that was stopped writes no end of its own.
    def agent_state(self) -> tuple:
        s = self.step("t2")
        return s["status"], s["duration_s"], s["latest"]

    def test_stopping_a_background_subagent_settles_its_step(self) -> None:
        self.launch_background_agent()
        cursor = self.store.steps(TASKDIR)["cursor"]
        block = {"type": "tool_result", "tool_use_id": "k1", "content": "stopped", "is_error": False}
        stopped = {"message": "Successfully stopped task: aa", "task_id": "aa"}
        self.append(rec("assistant", "21:21:30", call("k1", "TaskStop", task_id="aa")))
        self.append(rec("user", "21:22:00", block, toolUseResult=stopped))
        self.assertIn("t2", [s["id"] for s in self.steps(since=cursor)])
        self.assertEqual(("stopped", 120.0, None), self.agent_state())

    def test_a_background_subagents_notice_settles_its_step(self) -> None:
        for status, expected in (("killed", ("stopped", 120.0)), ("stopped", ("stopped", None)),
                                 ("failed", ("failed", 120.0)), ("completed", ("ok", 120.0))):
            for shape, record in notice_records(status, "21:22:00").items():
                with self.subTest(status=status, shape=shape):
                    self.main.unlink(missing_ok=True)
                    self.launch_background_agent()
                    cursor = self.store.steps(TASKDIR)["cursor"]
                    self.append(record.replace("<task-id>b1<", "<task-id>aa<"))
                    self.assertEqual(["t2"], [s["id"] for s in self.steps(since=cursor)])
                    self.assertEqual((*expected, None), self.agent_state())

    def test_a_subagent_resumed_after_its_notice_runs_again(self) -> None:
        path = self.launch_background_agent()
        self.append(notice_records("killed", "21:22:00")["queue"].replace("<task-id>b1<", "<task-id>aa<"))
        self.assertEqual("stopped", self.step("t2")["status"])
        self.append(rec("assistant", "21:30:00", call("s2", "Bash", command="make")), path)
        self.assertEqual(("running", None, "Ran make"), self.agent_state())

    def test_a_resumed_subagents_next_notice_settles_it_again(self) -> None:
        path = self.launch_background_agent()
        first = notice_records("completed", "21:22:00")["queue"].replace("<task-id>b1<", "<task-id>aa<")
        self.append(first)
        self.append(rec("assistant", "21:30:00", call("s2", "Bash", command="make")), path)
        # The first notice is delivered again, later: that says nothing new.
        self.append(first.replace("21:22:00", "21:31:00"))
        self.assertEqual("running", self.step("t2")["status"])
        second = notice_records("failed", "21:32:00")["queue"].replace("<task-id>b1<", "<task-id>aa<")
        self.append(second)
        self.assertEqual(("failed", 720.0, None), self.agent_state())

    def test_stopping_a_task_settles_its_command(self) -> None:
        self.backgrounded()
        self.append(rec("assistant", "21:20:40", call("k1", "TaskStop", task_id="b1")))
        block = {"type": "tool_result", "tool_use_id": "k1", "content": "stopped", "is_error": False}
        stopped = {"message": "Successfully stopped task: b1", "task_id": "b1"}
        self.append(rec("user", "21:20:49", block, toolUseResult=stopped))
        self.assertEqual(("stopped", 40.0), self.outcome())

    def test_a_subagents_command_is_settled_by_a_notice_in_the_main_transcript(self) -> None:
        path = self.launch_background_agent()
        self.append(rec("assistant", "21:20:09", call("s2", "Bash", command="make")), path)
        block = {"type": "tool_result", "tool_use_id": "s2", "content": STARTED, "is_error": False}
        self.append(rec("user", "21:20:10", block, toolUseResult={"backgroundTaskId": "b1"}), path)
        cursor = self.store.steps(TASKDIR, agent="aa")["cursor"]
        self.assertEqual("background", self.step("s2", agent="aa")["status"])
        self.append(notice_records("completed", "21:21:10")["queue"])
        changed = self.steps(since=cursor, agent="aa")
        self.assertEqual([("s2", "ok", 61.0)], [(s["id"], s["status"], s["duration_s"]) for s in changed])
        fresh = ringer_activity.ActivityStore(self.projects)
        self.assertEqual("ok", fresh.steps(TASKDIR, agent="aa")["steps"][-1]["status"])

    def test_a_notice_does_not_end_or_extend_a_subagent(self) -> None:
        path = self.launch_background_agent()
        self.append(result_for("s1", ts="21:21:30"), path)
        self.append(rec("assistant", "21:23:00", text("Report"), stop_reason="end_turn"), path)
        self.append(notice_records("completed", "21:29:00")["queue"], path)
        self.append(notice_records("completed", "21:29:00")["attachment"], path)
        s = self.step("t2")
        self.assertEqual(("ok", 180.0), (s["status"], s["duration_s"]))

    # The run's time window: one task folder is shared by every run of a manifest.
    def transcript(self, name: str, began: str, written: str, step_id: str) -> Path:
        path = self.folder / f"{name}.jsonl"
        self.append(rec("assistant", began, call(step_id, "Read", file_path="f")), path)
        os.utime(path, (epoch(written), epoch(written)))
        return path

    def window(self, started: str | None = None, ended: str | None = None) -> tuple:
        bounds = {"started": started and epoch(started), "ended": ended and epoch(ended)}
        data = self.store.steps(TASKDIR, **bounds)
        return data["available"], [s["id"] for s in data["steps"]], data["other_sessions"]

    def test_a_transcript_of_an_earlier_run_is_ignored(self) -> None:
        self.transcript("run1", "09:00:00", "09:05:00", "a")
        self.assertEqual((False, [], 0), self.window("18:00:00"))
        self.assertIsNone(self.store.detail(TASKDIR, "a", started=epoch("18:00:00")))
        self.assertEqual("", self.store.detail(TASKDIR, "a")["output"])

    def test_an_earlier_runs_worker_still_writing_is_ignored(self) -> None:
        self.transcript("run1", "09:00:00", "18:30:00", "a")
        self.assertEqual((False, [], 0), self.window("18:00:00"))
        self.assertEqual((False, [], 0), self.window("18:00:00", "18:10:00"))
        self.transcript("run2", "18:00:05", "18:00:06", "b")
        self.assertEqual((True, ["b"], 0), self.window("18:00:00"))

    def test_a_transcript_with_no_time_yet_in_a_live_run_is_kept(self) -> None:
        half = self.folder / "next.jsonl"
        self.append('{"type": "queue', half)
        os.utime(half, (epoch("18:00:05"),) * 2)
        self.assertEqual((True, [], 0), self.window("18:00:00"))
        self.append('-operation"}\n' + BASH.replace("21:20:09", "09:00:00"), half)
        os.utime(half, (epoch("18:00:09"),) * 2)
        self.assertEqual((False, [], 0), self.window("18:00:00"))

    def test_an_idle_poll_of_a_live_run_reads_no_transcript(self) -> None:
        self.transcript("own", "09:00:00", "09:30:00", "a")
        self.transcript("older", "08:00:00", "09:30:00", "b")
        cursor = self.store.steps(TASKDIR, started=epoch("08:59:00"))["cursor"]
        with unittest.mock.patch.object(Path, "open", side_effect=AssertionError("opened")):
            self.assertEqual([], self.store.steps(TASKDIR, since=cursor, started=epoch("08:59:00"))["steps"])

    def test_a_transcript_of_a_later_run_is_ignored(self) -> None:
        self.transcript("run1", "09:00:00", "09:05:00", "a")
        self.transcript("run2", "18:00:00", "18:05:00", "b")
        self.assertEqual((True, ["a"], 0), self.window("08:59:00", "09:06:00"))
        self.assertIsNotNone(self.store.detail(TASKDIR, "a", ended=epoch("09:06:00")))
        self.assertIsNone(self.store.detail(TASKDIR, "b", ended=epoch("09:06:00")))

    def test_a_retry_inside_the_run_is_followed(self) -> None:
        self.transcript("try1", "09:01:00", "09:02:00", "a")
        self.transcript("try2", "09:03:00", "09:04:00", "b")
        self.assertEqual((True, ["b"], 1), self.window("09:00:00", "09:05:00"))

    def test_clock_rounding_does_not_hide_the_runs_own_transcript(self) -> None:
        self.transcript("own", "09:00:00", "09:00:00", "a")
        self.assertEqual((True, ["a"], 0), self.window("09:00:01", "08:59:59"))

    def test_a_transcript_written_after_the_end_but_begun_before_it_stays(self) -> None:
        self.transcript("own", "09:00:00", "09:30:00", "a")
        self.assertEqual((True, ["a"], 0), self.window("08:59:00", "09:01:00"))

    def test_a_transcript_with_no_time_yet_written_after_the_end_is_ignored(self) -> None:
        self.transcript("own", "09:00:00", "09:05:00", "a")
        half = self.folder / "next.jsonl"
        self.append('{"type": "queue', half)
        os.utime(half, (epoch("18:00:00"), epoch("18:00:00")))
        self.assertEqual((True, ["a"], 0), self.window("08:59:00", "09:06:00"))

    def test_an_idle_poll_of_an_ended_run_reads_no_transcript(self) -> None:
        self.transcript("own", "09:00:00", "09:30:00", "a")
        self.transcript("later", "18:00:00", "18:05:00", "b")
        bounds = {"started": epoch("08:59:00"), "ended": epoch("09:06:00")}
        cursor = self.store.steps(TASKDIR, **bounds)["cursor"]
        with unittest.mock.patch.object(Path, "open", side_effect=AssertionError("opened")):
            self.assertEqual([], self.store.steps(TASKDIR, since=cursor, **bounds)["steps"])

    def test_transcript_dir_replaces_every_non_alphanumeric(self) -> None:
        self.assertEqual(
            Path("root") / "C--Users-d--open-engine-wt-1",
            ringer_activity.transcript_dir("C:\\Users\\d\\.open_engine\\wt 1", Path("root")),
        )

    def test_pairs_call_and_result(self) -> None:
        self.append(BASH + result_for("t1", ts="21:30:10"))
        data = self.store.steps(TASKDIR)
        self.assertEqual(
            (True, SESSION, 0, True),
            (data["available"], data["session"], data["other_sessions"], data["reset"]),
        )
        s = data["steps"][0]
        self.assertEqual(("t1", "ran", "Typecheck", "ok", 601.0),
                         (s["id"], s["kind"], s["summary"], s["status"], s["duration_s"]))
        self.assertEqual((1, at("21:20:09"), None, None), (s["seq"], s["time"], s["agent"], s["latest"]))

    def test_running_step_is_replaced_not_repeated(self) -> None:
        self.append(BASH)
        first = self.store.steps(TASKDIR)
        self.assertEqual("running", first["steps"][0]["status"])
        self.assertIsNone(first["steps"][0]["duration_s"])
        self.append(result_for("t1", is_error=True))
        second = self.store.steps(TASKDIR, since=first["cursor"])
        self.assertFalse(second["reset"])
        self.assertEqual([("t1", "failed")], [(s["id"], s["status"]) for s in second["steps"]])
        self.assertEqual([], self.store.steps(TASKDIR, since=second["cursor"])["steps"])

    def test_partial_last_line_waits_for_its_newline(self) -> None:
        line = BASH
        self.append(line[: len(line) // 2])
        self.assertEqual([], self.steps())
        self.append(line[len(line) // 2 :])
        self.assertEqual(["t1"], [s["id"] for s in self.steps()])

    def test_idle_poll_does_not_reopen_the_transcript(self) -> None:
        self.launch_background_agent()
        cursor = self.store.steps(TASKDIR)["cursor"]
        real_open = Path.open
        opened: list[str] = []

        def spy(path: Path, *args: object, **kwargs: object):
            opened.append(path.name)
            return real_open(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "open", spy):
            self.assertEqual([], self.steps(since=cursor))
        self.assertEqual([], [name for name in opened if name.endswith(".jsonl")])

    def test_only_appended_bytes_are_read(self) -> None:
        head = rec("assistant", "21:00:00", call("h", "Read", file_path="h"), pad="x" * 8192)
        self.append(head + BASH)
        self.steps()
        # Overwriting already-consumed bytes in place must go unnoticed.
        with self.main.open("r+b") as handle:
            handle.seek(len(head))
            handle.write(b"#" * (len(BASH) - 1))
        self.append(result_for("t1"))
        self.assertEqual([("h", "running"), ("t1", "ok")], [(s["id"], s["status"]) for s in self.steps()])

    def test_unknown_and_malformed_records_are_skipped(self) -> None:
        deep = "[" * 100_000 + "\n"
        junk = [
            json.dumps({"type": "api-request-blob", "message": {"content": [call("b1", "Read", file_path="f")]}}),
            "null",
            "[1]",
            "{not json",
            json.dumps({"type": "assistant", "message": "text"}),
            json.dumps({"type": "assistant", "message": {"content": "a string"}}),
            json.dumps({"type": "user", "message": {"content": "user text"}}),
            json.dumps({"type": "assistant", "message": {"content": [None, 1, {"type": "tool_use"}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": 5}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": ["x"], "name": "Bash"}]}}),
            json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": {}}]}}),
        ]
        self.append("".join(line + "\n" for line in junk) + deep)
        with self.main.open("ab") as handle:
            handle.write(b"\xff\xfe\x00\n")
        self.append(rec("assistant", "21:00:00", {"type": "thinking", "thinking": "hidden"}))
        self.append(rec("user", "21:00:01", text("user text")))
        self.append(BASH)
        self.assertEqual(["t1"], [s["id"] for s in self.steps()])

    def test_odd_field_types_do_not_raise(self) -> None:
        self.append(json.dumps({
            "type": "assistant", "timestamp": 5, "uuid": None,
            "message": {"content": [call("t9", 7), text("hi \ud800 there")]},  # type: ignore[arg-type]
        }) + "\n")
        self.append(json.dumps({
            "type": "user", "timestamp": "yesterday",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t9", "content": [1, {"text": 2}]}]},
        }) + "\n")
        steps = self.steps()
        self.assertEqual(("other", "ok", None, ""), (steps[0]["kind"], steps[0]["status"], steps[0]["duration_s"], steps[0]["time"]))
        steps[1]["summary"].encode("utf-8")  # a lone surrogate would raise
        self.store.detail(TASKDIR, "t9")["output"].encode("utf-8")

    def test_kinds_and_summaries(self) -> None:
        cases = [
            ("Bash", {"command": "ls -l\nsecond", "description": "List"}, "ran", "List"),
            ("Bash", {"command": "\n  ls -l\nsecond"}, "ran", "ls -l"),
            ("PowerShell", {"command": "Get-Date"}, "ran", "Get-Date"),
            ("Read", {"file_path": "a.py"}, "read", "a.py"),
            ("Grep", {"pattern": "def x", "path": "src"}, "searched", "def x"),
            ("Glob", {"pattern": "**/*.py"}, "searched", "**/*.py"),
            ("Edit", {"file_path": "b.py"}, "edited", "b.py"),
            ("Write", {"file_path": "c.py"}, "edited", "c.py"),
            ("NotebookEdit", {"notebook_path": "d.ipynb"}, "edited", "d.ipynb"),
            ("Agent", {"description": "Review it"}, "other", "Review it"),
            ("Task", {"description": "Old name"}, "other", "Old name"),
            ("WebFetch", {"url": "https://example.invalid"}, "other", "WebFetch"),
            ("Read", {"file_path": "x" * 500}, "read", "x" * 200),
        ]
        for index, (name, tool_input, _kind, _summary) in enumerate(cases):
            self.append(rec("assistant", f"21:00:{index:02}", call(f"k{index}", name, **tool_input)))
        self.append(rec("assistant", "21:01:00", text("\n\n  First line  \nSecond"), text("   ")))
        steps = self.steps()
        self.assertEqual(len(cases) + 1, len(steps))
        for step, (name, _input, kind, summary) in zip(steps, cases):
            with self.subTest(name=name, summary=summary[:20]):
                self.assertEqual((kind, summary), (step["kind"], step["summary"]))
        said = steps[-1]
        self.assertEqual(("u-21:01:00:0", "said", "First line", "ok"),
                         (said["id"], said["kind"], said["summary"], said["status"]))

    def test_newest_main_transcript_wins(self) -> None:
        older = self.folder / "older.jsonl"
        self.append(rec("assistant", "20:00:00", call("old", "Read", file_path="old")), older)
        os.utime(older, (1_000, 1_000))
        self.append(BASH)
        data = self.store.steps(TASKDIR)
        self.assertEqual((SESSION, 1, ["t1"]),
                         (data["session"], data["other_sessions"], [s["id"] for s in data["steps"]]))

    def test_a_newer_session_resets(self) -> None:
        self.append(BASH)
        os.utime(self.main, (1_000, 1_000))
        cursor = self.store.steps(TASKDIR)["cursor"]
        self.append(rec("assistant", "22:00:00", call("n1", "Read", file_path="n")), self.folder / "newer.jsonl")
        data = self.store.steps(TASKDIR, since=cursor)
        self.assertEqual((True, "newer", ["n1"]),
                         (data["reset"], data["session"], [s["id"] for s in data["steps"]]))

    def test_missing_folder_is_not_available(self) -> None:
        self.assertEqual({"available": False}, {k: v for k, v in self.store.steps("Z:/none").items() if k == "available"})
        self.assertIsNone(self.store.detail("Z:/none", "t1"))

    def test_hostile_taskdir_does_not_raise(self) -> None:
        for taskdir in ("x" * 5000, "a\x00b", ""):
            with self.subTest(taskdir=taskdir[:10]):
                self.assertFalse(self.store.steps(taskdir)["available"])

    def test_restarted_store_or_shrunk_file_resets(self) -> None:
        self.append(BASH + result_for("t1"))
        cursor = self.store.steps(TASKDIR)["cursor"]
        other = ringer_activity.ActivityStore(self.projects).steps(TASKDIR, since=cursor)
        self.assertEqual((True, ["t1"]), (other["reset"], [s["id"] for s in other["steps"]]))
        self.main.write_bytes(rec("assistant", "21:00:00", call("t7", "Read", file_path="z")).encode())
        shrunk = self.store.steps(TASKDIR, since=cursor)
        self.assertEqual((True, ["t7"]), (shrunk["reset"], [s["id"] for s in shrunk["steps"]]))
        self.assertTrue(self.store.steps(TASKDIR, since="garbage")["reset"])

    def test_parsers_beyond_the_limit_are_dropped_and_reset(self) -> None:
        store = ringer_activity.ActivityStore(self.projects, max_parsers=1)
        other = ringer_activity.transcript_dir("other", self.projects)
        other.mkdir()
        self.append(BASH, other / "s.jsonl")
        self.append(BASH)
        cursor = store.steps(TASKDIR)["cursor"]
        self.assertFalse(store.steps(TASKDIR, since=cursor)["reset"])
        store.steps("other")
        again = store.steps(TASKDIR, since=cursor)
        self.assertEqual((True, ["t1"]), (again["reset"], [s["id"] for s in again["steps"]]))

    def test_one_session_over_the_limit_is_not_reread_every_poll(self) -> None:
        store = ringer_activity.ActivityStore(self.projects, max_parsers=1)
        self.launch_background_agent()
        cursor = store.steps(TASKDIR)["cursor"]
        data = store.steps(TASKDIR, since=cursor)
        self.assertEqual((False, []), (data["reset"], data["steps"]))

    def test_background_subagent_runs_until_its_own_transcript_ends(self) -> None:
        self.launch_background_agent()
        s = self.step("t2")
        self.assertEqual(("running", "aa", "Read a.py"), (s["status"], s["agent"], s["latest"]))
        cursor = self.store.steps(TASKDIR)["cursor"]
        self.finish_subagent("aa")
        changed = self.steps(since=cursor)
        self.assertEqual([("t2", "ok", None, 60.0)],
                         [(s["id"], s["status"], s["latest"], s["duration_s"]) for s in changed])

    def test_new_subagent_activity_raises_the_parent_step(self) -> None:
        path = self.launch_background_agent()
        cursor = self.store.steps(TASKDIR)["cursor"]
        self.append(rec("assistant", "21:22:00", call("s2", "Bash", command="make")), path)
        self.assertEqual([("t2", "Ran make")], [(s["id"], s["latest"]) for s in self.steps(since=cursor)])

    def test_a_subagents_newest_search_reads_searched(self) -> None:
        path = self.launch_background_agent()
        self.append(rec("assistant", "21:22:00", call("s2", "Grep", pattern="def x")), path)
        self.assertEqual("Searched def x", self.step("t2")["latest"])

    def test_subagent_ends_on_end_turn_unless_something_follows(self) -> None:
        path = self.launch_background_agent()
        self.append(result_for("s1", ts="21:21:30"), path)
        self.append(rec("assistant", "21:23:00", text("Report"), stop_reason="end_turn"), path)
        s = self.step("t2")
        self.assertEqual(("ok", None, 180.0), (s["status"], s["latest"], s["duration_s"]))
        self.append(rec("user", "21:24:00", text("one more thing")), path)
        s = self.step("t2")
        self.assertEqual(("running", "Said Report"), (s["status"], s["latest"]))

    def test_foreground_agent_takes_its_result(self) -> None:
        self.append(rec("assistant", "21:20:00", call("t2", "Task", description="Review")))
        self.subagent("aa", "t2", rec("assistant", "21:20:30", text("Looking"), stop_reason="end_turn"))
        self.assertEqual(("running", "aa"), (self.step("t2")["status"], self.step("t2")["agent"]))
        self.append(result_for("t2", ts="21:21:00", is_error=True))
        s = self.step("t2")
        self.assertEqual(("failed", "aa", None, 30.0), (s["status"], s["agent"], s["latest"], s["duration_s"]))

    def test_subagent_view_has_its_own_steps_and_cursor(self) -> None:
        self.launch_background_agent()
        main = self.store.steps(TASKDIR)
        data = self.store.steps(TASKDIR, since=main["cursor"], agent="aa")
        self.assertEqual((True, True, ["s1"]),
                         (data["available"], data["reset"], [s["id"] for s in data["steps"]]))
        self.assertEqual([], self.steps(since=data["cursor"], agent="aa"))
        self.assertEqual("a.py", self.store.detail(TASKDIR, "s1", agent="aa")["input"].split('"')[3])

    def test_subagent_id_must_be_one_that_was_listed(self) -> None:
        self.launch_background_agent()
        self.steps()
        outside = self.folder / "x.jsonl"
        self.append(BASH, outside)
        os.utime(outside, (1_000, 1_000))
        for agent in ("../../x", "zz", "agent-aa", "AA"):
            with self.subTest(agent=agent):
                with unittest.mock.patch.object(Path, "open", side_effect=AssertionError("opened")):
                    self.assertFalse(self.store.steps(TASKDIR, agent=agent)["available"])
                    self.assertIsNone(self.store.detail(TASKDIR, "t1", agent=agent))

    def test_bad_meta_is_ignored(self) -> None:
        path = self.launch_background_agent()
        meta = path.with_suffix(".meta.json")
        for body in ("{half", "[1]", json.dumps({"toolUseId": ["t2"]})):
            with self.subTest(body=body):
                meta.write_text(body, encoding="utf-8")
                s = ringer_activity.ActivityStore(self.projects).steps(TASKDIR)["steps"][0]
                self.assertEqual(("running", None), (s["status"], s["agent"]))

    def test_half_written_meta_keeps_the_last_good_one(self) -> None:
        path = self.launch_background_agent()
        self.finish_subagent("aa")
        first = self.store.steps(TASKDIR)
        meta = path.with_suffix(".meta.json")
        for body in ("{half", "[1]", None):
            with self.subTest(body=body):
                meta.unlink() if body is None else meta.write_text(body, encoding="utf-8")
                data = self.store.steps(TASKDIR, since=first["cursor"])
                self.assertEqual((False, []), (data["reset"], data["steps"]))
                self.assertEqual(("ok", "aa"), (self.step("t2")["status"], self.step("t2")["agent"]))

    def three_agents(self) -> None:
        for number, agent in enumerate(("aa", "bb", "cc")):
            self.append(rec("assistant", f"21:20:0{number}", call(f"g{number}", "Agent", description=agent)))
            self.subagent(agent, f"g{number}", rec("assistant", "21:21:00", call(f"s-{agent}", "Read", file_path="f")))

    def test_an_agent_view_does_not_evict_its_own_session(self) -> None:
        store = ringer_activity.ActivityStore(self.projects, max_parsers=2)
        self.three_agents()
        cursor = store.steps(TASKDIR)["cursor"]
        store.steps(TASKDIR, agent="aa")
        again = store.steps(TASKDIR, since=cursor)
        self.assertEqual((False, []), (again["reset"], again["steps"]))

    def test_the_older_session_is_evicted_once_over_the_budget(self) -> None:
        self.three_agents()
        other = ringer_activity.transcript_dir("other", self.projects)
        other.mkdir()
        self.append(BASH, other / "s.jsonl")
        for budget, evicted in ((5, False), (4, True)):
            with self.subTest(budget=budget):
                store = ringer_activity.ActivityStore(self.projects, max_parsers=budget)
                first = store.steps(TASKDIR)["cursor"]
                second = store.steps("other")["cursor"]
                self.assertFalse(store.steps("other", since=second)["reset"])
                self.assertEqual(evicted, store.steps(TASKDIR, since=first)["reset"])

    def test_a_file_rewritten_longer_in_place_resets(self) -> None:
        self.append(BASH)
        cursor = self.store.steps(TASKDIR)["cursor"]
        with self.main.open("r+b") as handle:
            handle.write("".join(
                rec("assistant", f"22:00:0{n}", call(f"n{n}", "Read", file_path="n")) for n in range(3)
            ).encode())
        data = self.store.steps(TASKDIR, since=cursor)
        self.assertEqual((True, ["n0", "n1", "n2"]), (data["reset"], [s["id"] for s in data["steps"]]))

    def test_a_file_replaced_by_a_longer_one_with_the_same_head_resets(self) -> None:
        head = rec("assistant", "21:00:00", call("h", "Read", file_path="h"), pad="x" * 8192)
        self.append(head + BASH)
        cursor = self.store.steps(TASKDIR)["cursor"]
        other = self.folder / "next.tmp"
        self.append(head + BASH.replace("t1", "t5") + BASH.replace("t1", "t6"), other)
        os.replace(other, self.main)
        data = self.store.steps(TASKDIR, since=cursor)
        self.assertEqual((True, ["h", "t5", "t6"]), (data["reset"], [s["id"] for s in data["steps"]]))

    def test_a_short_file_still_growing_does_not_reset(self) -> None:
        self.append(BASH)
        cursor = self.store.steps(TASKDIR)["cursor"]
        for piece in (BASH.replace("t1", "t5"), "{", '"type": 1}\n'):
            self.append(piece)
            data = self.store.steps(TASKDIR, since=cursor)
            self.assertFalse(data["reset"])
            cursor = data["cursor"]

    def test_one_unreadable_transcript_does_not_hide_the_others(self) -> None:
        self.append(BASH, self.folder / "0bad.jsonl")
        self.append(BASH)
        real_stat = Path.stat

        def stat(path: Path, *args: object, **kwargs: object):
            if path.name == "0bad.jsonl":
                raise PermissionError(path.name)
            return real_stat(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "stat", stat):
            data = self.store.steps(TASKDIR)
        self.assertEqual((True, SESSION, 0), (data["available"], data["session"], data["other_sessions"]))

    def test_two_cursors_on_one_store_are_independent(self) -> None:
        self.append(BASH)
        early = self.store.steps(TASKDIR)["cursor"]
        self.append(rec("assistant", "21:21:00", call("t5", "Read", file_path="f")))
        late = self.store.steps(TASKDIR)["cursor"]
        self.append(result_for("t1"))
        self.assertEqual(["t1"], [s["id"] for s in self.steps(since=late)])
        self.assertEqual(["t1", "t5"], [s["id"] for s in self.steps(since=early)])
        self.assertEqual(["t1"], [s["id"] for s in self.steps(since=late)])

    def test_a_read_split_inside_a_multi_byte_character(self) -> None:
        record = {"type": "assistant", "uuid": "u", "message": {"content": [text("caf\u00e9 ready")]}}
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        split = line.index("\u00e9".encode("utf-8")) + 1
        with self.main.open("ab") as handle:
            handle.write(line[:split])
        self.assertEqual([], self.steps())
        with self.main.open("ab") as handle:
            handle.write(line[split:])
        self.assertEqual(["caf\u00e9 ready"], [s["summary"] for s in self.steps()])

    def test_detail_returns_input_and_output(self) -> None:
        self.append(BASH + result_for("t1", [text("line one"), {"type": "image"}, text("line two")]))
        detail = self.store.detail(TASKDIR, "t1")
        self.assertEqual("npm run typecheck", json.loads(detail["input"])["command"])
        self.assertEqual("line one\nline two", detail["output"])
        self.assertIsNone(self.store.detail(TASKDIR, "nope"))

    def test_detail_is_cut_to_20_kb(self) -> None:
        self.append(rec("assistant", "21:00:00", call("t1", "Write", file_path="f", content="é" * 50_000)))
        self.append(result_for("t1", "é" * 50_000))
        detail = self.store.detail(TASKDIR, "t1")
        for key in ("input", "output"):
            with self.subTest(key=key):
                self.assertGreater(len(detail[key].encode()), 20 * 1024 - 4)
                self.assertLessEqual(len(detail[key].encode()), 20 * 1024 + 40)


class ActivityEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = unittest.mock.patch.dict(os.environ, {"RINGER_HOME": str(root / "home")})
        env.start()
        self.addCleanup(env.stop)
        state = self.state = root / "state"
        (state / "runs").mkdir(parents=True)
        taskdir = str(root / "work" / "task_1")
        run = {"run_id": "run 1", "tasks": [{"key": "a/b", "taskdir": taskdir}]}
        (state / "runs" / "run 1.json").write_text(json.dumps(run), encoding="utf-8")
        # A state file outside runs/, for the traversal request to aim at.
        outside = {"tasks": [{"key": "y", "taskdir": taskdir}]}
        (root / "x.json").write_text(json.dumps(outside), encoding="utf-8")
        self.taskdir = taskdir
        folder = self.folder = ringer_activity.transcript_dir(taskdir, root / "projects")
        folder.mkdir(parents=True)
        (folder / f"{SESSION}.jsonl").write_text(BASH + result_for("t1", "clean"), encoding="utf-8")
        server = ringer.PersistentHudServer(state, preferred_port=0, open_viewer=False)
        server.activity_root = root / "projects"
        self.base = f"http://127.0.0.1:{server.start()}"
        self.addCleanup(server.stop)

    def run_state(self, run_id: str, started: str, *, written: str | None = None, **extra: object) -> None:
        run = {"run_id": run_id, "started_at": at(started), "tasks": [{"key": "a", "taskdir": self.taskdir}], **extra}
        path = self.state / "runs" / f"{run_id}.json"
        path.write_text(json.dumps(run), encoding="utf-8")
        if written:
            os.utime(path, (epoch(written), epoch(written)))

    def transcript(self, name: str, began: str, written: str, step_id: str) -> None:
        path = self.folder / f"{name}.jsonl"
        path.write_text(rec("assistant", began, call(step_id, "Read", file_path="f")), encoding="utf-8")
        os.utime(path, (epoch(written), epoch(written)))

    def shown(self, run_id: str) -> tuple:
        data = self.get(f"/api/activity/{run_id}/a")
        return data["available"], [s["id"] for s in data["steps"]]

    # Whether an unfinished run's Ringer is still there. /api/runs and the trail's
    # time window share one decision.
    def recorded(self, run_id: str = "r", *, age_s: float = 0.0, **extra: object) -> Path:
        run = {"run_id": run_id, "state": "live", "finished": False, "pid": os.getpid(),
               "started_at": at("09:00:00"), "tasks": [{"key": "a", "taskdir": self.taskdir}], **extra}
        path = self.state / "runs" / f"{run_id}.json"
        path.write_text(json.dumps(run), encoding="utf-8")
        os.utime(path, (time.time() - age_s,) * 2)
        return path

    def listed(self, run_id: str = "r") -> str:
        return {r["run_id"]: r for r in self.get("/api/runs")["runs"] if "run_id" in r}[run_id]["state"]

    def dead_pid(self) -> int:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=60)
        pid = proc.pid
        del proc  # Windows keeps the pid while a handle on the process is open
        return pid

    def test_a_run_whose_ringer_was_killed_is_listed_as_died(self) -> None:
        for age_s in (0.0, 7200.0):
            with self.subTest(age_s=age_s):
                path = self.recorded(pid=self.dead_pid(), age_s=age_s)
                before = path.read_bytes(), path.stat().st_mtime_ns
                self.assertEqual("died", self.listed())
                self.assertEqual(before, (path.read_bytes(), path.stat().st_mtime_ns))

    def test_a_finished_run_is_not_died(self) -> None:
        self.recorded(pid=self.dead_pid(), state="finished", finished=True, age_s=7200)
        self.assertEqual("finished", self.listed())

    def test_an_unchanged_state_file_is_read_once(self) -> None:
        path = self.recorded("dead", pid=self.dead_pid())
        read_text, reads = Path.read_text, []

        def counting(target: Path, *args: object, **kwargs: object) -> str:
            reads.append(target.name)
            return read_text(target, *args, **kwargs)

        with unittest.mock.patch.object(Path, "read_text", counting):
            for scan in (ringer.scan_hud_run_states, ringer.scan_run_states):
                reads.clear()
                scan(self.state)
                self.assertEqual(1, reads.count(path.name), scan.__name__)

    def test_a_run_finishing_just_after_it_was_read_is_not_died(self) -> None:
        pid, read_text = self.dead_pid(), Path.read_text
        for same_size_and_time in (False, True):  # a coarse clock can leave only a new file
            for name, scan in (("dashboard", ringer.scan_hud_run_states), ("index", ringer.scan_run_states)):
                with self.subTest(name, same_size_and_time=same_size_and_time):
                    path = self.recorded("dead", pid=pid, pad="x" * 40)
                    before = path.stat()
                    done = dict(json.loads(path.read_text(encoding="utf-8")), state="finished", finished=True)
                    if same_size_and_time:
                        done["pad"] = "x" * (40 - (len(json.dumps(done)) - before.st_size))

                    def finishing(target: Path, *args: object, **kwargs: object) -> str:
                        text = read_text(target, *args, **kwargs)
                        if target == path and '"finished": false' in text:
                            ringer.atomic_write_text(path, json.dumps(done))
                            if same_size_and_time:
                                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                                self.assertEqual(before.st_size, path.stat().st_size)
                        return text

                    with unittest.mock.patch.object(Path, "read_text", finishing):
                        entry = next(r for r in scan(self.state) if r["run_id"] == "dead")
                    self.assertEqual("finished", entry["state"])

    def test_a_stale_run_that_writes_just_after_it_was_read_stays_live(self) -> None:
        # No start time recorded, so only the file's age says it was abandoned.
        read_text = Path.read_text
        for name, scan in (("dashboard", ringer.scan_hud_run_states), ("index", ringer.scan_run_states)):
            with self.subTest(name):
                path = self.recorded("stale", age_s=7200)
                again = path.read_text(encoding="utf-8")
                writes = []

                def resuming(target: Path, *args: object, **kwargs: object) -> str:
                    text = read_text(target, *args, **kwargs)
                    if target == path and not writes:
                        writes.append(ringer.atomic_write_text(path, again))
                    return text

                with unittest.mock.patch.object(Path, "read_text", resuming):
                    entry = next(r for r in scan(self.state) if r["run_id"] == "stale")
                self.assertEqual((1, "live"), (len(writes), entry["state"]))

    def test_the_index_page_lists_a_killed_run_as_died(self) -> None:
        dead = self.recorded("dead", pid=self.dead_pid(), age_s=600)
        self.recorded("working")
        before = dead.read_bytes(), dead.stat().st_mtime_ns
        entries = [e for e in ringer.scan_run_states(self.state) if e["run_id"] in ("dead", "working")]
        self.assertEqual({"dead": "died", "working": "live"}, {e["run_id"]: e["state"] for e in entries})
        self.assertEqual(before, (dead.read_bytes(), dead.stat().st_mtime_ns))
        # Newest first still, by when each run last wrote.
        self.assertEqual(["working", "dead"], [e["run_id"] for e in entries])
        self.assertIn(">died</span>", ringer.render_artifact_index_html(entries))

    def test_a_stale_state_file_alone_does_not_make_a_run_died(self) -> None:
        start = ringer.process_start_time(os.getpid())
        identity = {} if start is None else {"pid_start": start, "pid_boot": ringer.process_boot_id()}
        cases = [("unidentified, briefly stale", {"age_s": 600})]
        if start is not None:
            cases.append(("same process, long stale", {"age_s": 7 * 86400, **identity}))
        for name, extra in cases:
            with self.subTest(name):
                self.recorded(**extra)
                self.assertEqual("live", self.listed())

    def test_an_unidentified_pid_on_a_long_dead_file_was_reused(self) -> None:
        self.recorded(age_s=7200)
        self.assertEqual("died", self.listed())

    @unittest.skipIf(ringer.process_start_time(os.getpid()) is None, "no process start times here")
    def test_a_reused_pid_is_recognised_by_its_start_time(self) -> None:
        other = {"pid_start": 1.0, "pid_boot": ringer.process_boot_id()}
        self.recorded(**other)
        self.assertEqual("died", self.listed())
        # A state written before runs recorded it: the active-run entry has it.
        self.recorded()
        entry = {"r": {"pid": os.getpid(), **other}}
        ringer.active_runs_path().parent.mkdir(parents=True, exist_ok=True)
        ringer.active_runs_path().write_text(json.dumps(entry), encoding="utf-8")
        self.assertEqual("died", self.listed())

    def test_a_run_that_finishes_while_being_checked_is_not_died(self) -> None:
        self.recorded()

        def exits(*_args: object) -> bool:
            self.recorded(state="finished", finished=True)
            return False

        with unittest.mock.patch.object(ringer, "pid_is_alive", exits):
            self.assertEqual("finished", self.listed())

    def test_the_window_of_a_stale_but_alive_run_stays_open(self) -> None:
        self.two_runs()
        self.transcript("run2", "23:59:00", "23:59:30", "b")
        start = ringer.process_start_time(os.getpid())
        identity = {} if start is None else {"pid_start": start, "pid_boot": ringer.process_boot_id()}
        self.recorded(age_s=600, **identity)
        self.assertEqual((True, ["b"]), self.shown("r"))

    def test_the_run_records_which_process_it_is(self) -> None:
        writer = ringer.StateWriter(
            "r", "n", "i", self.state, {}, datetime.now(), [], threading.RLock()
        )
        state = writer.snapshot()
        self.assertEqual(ringer.process_start_time(os.getpid()), state["pid_start"])
        self.assertEqual(ringer.process_boot_id(), state["pid_boot"])

    def two_runs(self) -> None:
        (self.folder / f"{SESSION}.jsonl").unlink()
        self.transcript("run1", "09:00:10", "09:05:00", "a")

    def test_a_later_run_does_not_show_a_died_runs_steps(self) -> None:
        self.two_runs()
        self.run_state("one", "09:00:00", written="09:05:00")
        self.run_state("two", "18:00:00", pid=os.getpid())  # no transcript: another engine
        self.assertEqual((False, []), self.shown("two"))
        self.assertEqual((True, ["a"]), self.shown("one"))

    def test_an_earlier_run_does_not_show_a_later_runs_steps(self) -> None:
        self.two_runs()
        self.transcript("run2", "18:00:10", "18:05:00", "b")
        # Finished, and died with its pid gone.
        for extra in ({"finished": True, "pid": os.getpid()}, {"pid": 2**31 - 7}):
            with self.subTest(extra=extra):
                self.run_state("one", "09:00:00", written="09:05:00", **extra)
                self.assertEqual((True, ["a"]), self.shown("one"))
                self.assert_not_found("/api/activity/one/a?detail=b")

    def test_a_rerun_whose_worker_never_started_shows_nothing(self) -> None:
        self.two_runs()
        self.run_state("two", "18:00:00", written="18:00:02", finished=True)
        self.assertEqual((False, []), self.shown("two"))
        self.assert_not_found("/api/activity/two/a?detail=a")

    def test_a_live_run_has_no_end(self) -> None:
        self.two_runs()
        self.transcript("run2", "23:59:00", "23:59:30", "b")
        self.run_state("one", "09:00:00", pid=os.getpid())
        self.assertEqual((True, ["b"]), self.shown("one"))

    def get(self, path: str) -> dict:
        with urlopen(self.base + path, timeout=5) as response:
            self.assertEqual("no-store", response.headers["Cache-Control"])
            return json.loads(response.read())

    def assert_not_found(self, path: str) -> None:
        with self.assertRaises(HTTPError) as caught:
            urlopen(self.base + path, timeout=5)
        self.addCleanup(caught.exception.close)
        self.assertEqual(404, caught.exception.code)

    def test_a_known_task_returns_its_steps_then_only_changes(self) -> None:
        data = self.get("/api/activity/run%201/a%2Fb")
        self.assertEqual((True, True, ["t1"]), (data["available"], data["reset"], [s["id"] for s in data["steps"]]))
        later = self.get(f"/api/activity/run%201/a%2Fb?since={data['cursor']}")
        self.assertEqual((False, []), (later["reset"], later["steps"]))

    def test_detail_and_unknown_detail(self) -> None:
        detail = self.get("/api/activity/run%201/a%2Fb?detail=t1")
        self.assertEqual("clean", detail["output"])
        self.assertIn("npm run typecheck", detail["input"])
        self.assert_not_found("/api/activity/run%201/a%2Fb?detail=nope")
        self.assert_not_found("/api/activity/run%201/a%2Fb?detail=t1&agent=nope")

    def test_an_unknown_agent_is_unavailable(self) -> None:
        self.assertFalse(self.get("/api/activity/run%201/a%2Fb?agent=nope")["available"])

    def test_an_unknown_run_or_task_is_not_found(self) -> None:
        for path in ("run%202/a%2Fb", "run%201/other", "run%201", "..%2f..%2fx/y", "..%2Fx/y"):
            with self.subTest(path=path):
                self.assert_not_found(f"/api/activity/{path}")

    def test_the_request_cannot_choose_the_task_folder(self) -> None:
        plain = self.get("/api/activity/run%201/a%2Fb")
        forged = self.get("/api/activity/run%201/a%2Fb?taskdir=C:/other")
        self.assertEqual(plain["steps"], forged["steps"])
        self.assertTrue(forged["steps"])

    def test_runs_advertise_the_activity_feature(self) -> None:
        self.assertIn("activity", self.get("/api/runs")["features"])

    def test_default_transcript_root_follows_the_claude_config_dir(self) -> None:
        state = Path("state")
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "cfg"}):
            self.assertEqual(Path("cfg") / "projects", ringer.PersistentHudServer(state).activity_root)
            os.environ.pop("CLAUDE_CONFIG_DIR")
            self.assertEqual(Path.home() / ".claude" / "projects", ringer.PersistentHudServer(state).activity_root)


class SiblingImportTests(unittest.TestCase):
    def test_copy_without_ringer_activity_names_it(self) -> None:
        with tempfile.TemporaryDirectory() as lone:
            for name in ("ringer.py", "ringer_pid.py"):
                shutil.copy(ROOT / name, lone)
            proc = subprocess.run(
                [sys.executable, str(Path(lone) / "ringer.py"), "--help"],
                cwd=lone, capture_output=True, text=True, timeout=60,
                env={**os.environ, "RINGER_NO_SELF_UPDATE": "1", "RINGER_NO_HUD": "1"},
            )
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("ringer_activity.py", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
