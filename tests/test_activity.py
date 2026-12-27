from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
import ringer_activity  # noqa: E402

TASKDIR = "C:\\work\\.ringer\\task_1"
SESSION = "11111111-aaaa"


def at(time: str) -> str:
    return f"2026-12-28T{time}.000Z"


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
            ("Grep", {"pattern": "def x", "path": "src"}, "read", "def x"),
            ("Glob", {"pattern": "**/*.py"}, "read", "**/*.py"),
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
        state = root / "state"
        (state / "runs").mkdir(parents=True)
        taskdir = str(root / "work" / "task_1")
        run = {"run_id": "run 1", "tasks": [{"key": "a/b", "taskdir": taskdir}]}
        (state / "runs" / "run 1.json").write_text(json.dumps(run), encoding="utf-8")
        # A state file outside runs/, for the traversal request to aim at.
        outside = {"tasks": [{"key": "y", "taskdir": taskdir}]}
        (root / "x.json").write_text(json.dumps(outside), encoding="utf-8")
        folder = ringer_activity.transcript_dir(taskdir, root / "projects")
        folder.mkdir(parents=True)
        (folder / f"{SESSION}.jsonl").write_text(BASH + result_for("t1", "clean"), encoding="utf-8")
        server = ringer.PersistentHudServer(state, preferred_port=0, open_viewer=False)
        server.activity_root = root / "projects"
        self.base = f"http://127.0.0.1:{server.start()}"
        self.addCleanup(server.stop)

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
