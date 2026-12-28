"""Read Claude Code's live JSONL transcripts as the steps Ringside shows.

Transcripts are untrusted and are being written while they are read: a missing
file, a half line or an odd record is skipped, never raised.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

DETAIL_LIMIT_BYTES = 20 * 1024
SUMMARY_LIMIT = 200
# Bytes of a transcript's start compared to notice that it was replaced.
HEAD_BYTES = 4096
AGENT_TOOLS = ("Agent", "Task")
SHELL_TOOLS = ("Bash", "PowerShell")
ASYNC_LAUNCH = "Async agent launched successfully"
# The result of a command that is still running: started there, or moved there.
BACKGROUND_LAUNCH = re.compile(
    r"Command (?:running in background with ID:|was moved to the background \(ID:"
    r"|did not complete within its [^\n]*moved to the background)"
)
NOTICE = "<task-notification>"
# Completion notice status -> step status; an unknown status settles nothing.
NOTICE_STATUS = {"completed": "ok", "failed": "failed", "killed": "stopped", "stopped": "stopped"}
# Allowance for clock and file-time rounding, at the ends of a run's window and
# between a subagent's last record and the notice that it ended.
WINDOW_SLACK_S = 2.0
# How far into a transcript to look for the time it began.
BEGAN_LINES = 50

# tool name -> (kind, input keys tried in order for the summary)
TOOL_KINDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "Bash": ("ran", ("description", "command")),
    "PowerShell": ("ran", ("description", "command")),
    "Read": ("read", ("file_path",)),
    "Grep": ("searched", ("pattern",)),
    "Glob": ("searched", ("pattern",)),
    "Edit": ("edited", ("file_path",)),
    "Write": ("edited", ("file_path",)),
    "NotebookEdit": ("edited", ("notebook_path", "file_path")),
    "Agent": ("other", ("description",)),
    "Task": ("other", ("description",)),
}


# Verbs for a running subagent's newest step; kind "other" is the bare summary.
LATEST_VERBS = {
    "said": "Said", "ran": "Ran", "read": "Read", "searched": "Searched", "edited": "Edited",
}


def transcript_dir(taskdir: str, projects_root: Path) -> Path:
    return projects_root / re.sub(r"[^A-Za-z0-9]", "-", taskdir)


def _clean(value: str) -> str:
    # JSON allows lone surrogates, which cannot be encoded later.
    return value.encode("utf-8", "replace").decode("utf-8")


def _cut(value: str) -> str:
    data = value.encode("utf-8", "replace")
    if len(data) <= DETAIL_LIMIT_BYTES:
        return data.decode("utf-8")
    return data[:DETAIL_LIMIT_BYTES].decode("utf-8", "ignore") + "\n[cut]"


def _first_line(value: object) -> str:
    if not isinstance(value, str):
        return ""
    line = next((line.strip() for line in value.splitlines() if line.strip()), "")
    return _clean(line[:SUMMARY_LIMIT])


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    )


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _first_timestamp(path: Path) -> float | None:
    try:
        with path.open("rb") as handle:
            for _, line in zip(range(BEGAN_LINES), handle):
                try:
                    at = _timestamp(json.loads(line).get("timestamp"))
                except Exception:  # an odd or half-written record
                    continue
                if at is not None:
                    return at
    except OSError:
        pass
    return None


def _notice_text(record: dict[str, Any]) -> str:
    """The task completion notice a record carries, in any of the three shapes."""
    kind = record.get("type")
    text = None
    if kind == "queue-operation" and record.get("operation") == "enqueue":
        text = record.get("content")
    elif kind == "attachment":
        attachment = record.get("attachment")
        if isinstance(attachment, dict) and attachment.get("commandMode") == "task-notification":
            text = attachment.get("prompt")
    elif kind == "user":
        origin, message = record.get("origin"), record.get("message")
        if isinstance(origin, dict) and origin.get("kind") == "task-notification" and isinstance(message, dict):
            text = message.get("content")
    return text if isinstance(text, str) and text.startswith(NOTICE) else ""


def _read_meta(path: Path) -> dict[str, Any] | None:
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return meta if isinstance(meta, dict) else None


@dataclass
class _Step:
    id: str
    seq: int
    time: str
    at: float | None
    kind: str
    summary: str
    status: str
    rev: int
    tool: str = ""
    input: str = ""
    output: str = ""
    duration_s: float | None = None
    background: bool = False  # a subagent launched to run on its own
    task_id: str = ""  # a shell command's background task
    # (status, duration_s, agent, latest) as shown, once a subagent is taken into account.
    shown: tuple[str, float | None, str | None, str | None] | None = None

    def public(self) -> dict[str, Any]:
        status, duration_s, agent, latest = self.shown or (self.status, self.duration_s, None, None)
        return {
            "id": self.id,
            "seq": self.seq,
            "time": self.time,
            "kind": self.kind,
            "summary": self.summary,
            "status": status,
            "duration_s": duration_s,
            "agent": agent,
            "latest": latest,
        }


class _Parser:
    """One transcript file, read incrementally from the last complete line."""

    def __init__(self, path: Path, tick: Callable[[], int]) -> None:
        self.path = path
        self._tick = tick
        self._reset()

    def _reset(self) -> None:
        self.offset = 0
        self.head = b""
        self.inode: int | None = None
        self.steps: dict[str, _Step] = {}
        # Cursors older than this revision were issued against other content.
        self.base = self._tick()
        self.ended = False
        self.last_at: float | None = None
        # Background task id (a subagent's is its agent id) -> (status, when),
        # from its latest completion notice or TaskStop. A resumed subagent ends
        # more than once; one notice is also delivered more than once.
        self.notices: dict[str, tuple[str, float | None]] = {}
        self.noticed: set[int] = set()  # hashes of the notice texts read

    def refresh(self) -> None:
        try:
            stat = self.path.stat()
            if stat.st_size < self.offset or self.inode not in (None, stat.st_ino):
                self._reset()
            self.inode = stat.st_ino
            if stat.st_size == self.offset:
                return
            with self.path.open("rb") as handle:
                # Only consumed bytes are compared, so a growing file always matches.
                if handle.read(len(self.head)) != self.head:
                    self._reset()
                    self.inode = stat.st_ino
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return
        end = data.rfind(b"\n") + 1
        self.offset += end
        self.head += data[:end][: HEAD_BYTES - len(self.head)]
        for line in data[:end].split(b"\n"):
            try:
                self._record(json.loads(line))
            except Exception:  # one bad record must not lose the rest
                continue

    def _record(self, record: object) -> None:
        if not isinstance(record, dict):
            return
        stamp = record.get("timestamp")
        time = _clean(stamp) if isinstance(stamp, str) else ""
        at = _timestamp(time)
        self._notice(_notice_text(record), at)
        if record.get("type") not in ("user", "assistant"):
            return
        message = record.get("message")
        if not isinstance(message, dict):
            return
        if at is not None:
            self.last_at = at
        assistant = record["type"] == "assistant"
        self.ended = assistant and message.get("stop_reason") == "end_turn"
        content = message.get("content")
        if not isinstance(content, list):
            return
        uuid = record.get("uuid")
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if assistant and kind == "tool_use":
                self._call(block, time, at)
            elif assistant and kind == "text":
                prefix = uuid if isinstance(uuid, str) and uuid else f"#{len(self.steps)}"
                self._said(block.get("text"), f"{prefix}:{index}", time, at)
            elif not assistant and kind == "tool_result":
                self._result(block, at, record.get("toolUseResult"))

    def _notice(self, text: str, at: float | None) -> None:
        head = text.split("<summary>")[0]
        found = re.search(r"<status>([^<]*)</status>", head)
        status = NOTICE_STATUS.get(found[1]) if found else None
        if status is None or hash(text) in self.noticed:
            return
        self.noticed.add(hash(text))
        # "stopped" is reported when the session is next resumed, not when it stopped.
        if found[1] == "stopped":
            at = None
        for task_id in re.findall(r"<task-id>([^<]+)</task-id>", head):
            self.notices[task_id] = (status, at)
            self._settle(task_id, status, at)

    def _settle(self, task_id: str, status: str, at: float | None) -> None:
        for step in self.steps.values():
            if step.task_id == task_id and step.status == "background":
                self._end(step, status, at)
                step.rev = self._tick()
                step.shown = None

    def _end(self, step: _Step, status: str, at: float | None) -> None:
        step.status = status
        if at is not None and step.at is not None:
            step.duration_s = round(max(0.0, at - step.at), 3)

    def _add(self, step_id: str, time: str, at: float | None, **fields: Any) -> None:
        old = self.steps.get(step_id)
        seq = old.seq if old else len(self.steps) + 1
        self.steps[step_id] = _Step(id=step_id, seq=seq, time=time, at=at, rev=self._tick(), **fields)

    def _said(self, text: object, step_id: str, time: str, at: float | None) -> None:
        summary = _first_line(text)
        if summary:
            self._add(step_id, time, at, kind="said", summary=summary, status="ok", output=_cut(str(text)))

    def _call(self, block: dict[str, Any], time: str, at: float | None) -> None:
        step_id = block.get("id")
        if not isinstance(step_id, str) or not step_id:
            return
        tool = block.get("name") if isinstance(block.get("name"), str) else ""
        tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
        kind, keys = TOOL_KINDS.get(tool, ("other", ()))
        summary = next(filter(None, (_first_line(tool_input.get(key)) for key in keys)), "")
        self._add(
            step_id,
            time,
            at,
            kind=kind,
            summary=summary or _first_line(tool),
            status="running",
            tool=tool,
            input=_cut(json.dumps(tool_input, indent=2, ensure_ascii=False)),
        )

    def _result(self, block: dict[str, Any], at: float | None, extra: object) -> None:
        step_id = block.get("tool_use_id")
        step = self.steps.get(step_id) if isinstance(step_id, str) else None
        if step is None:
            return
        output = _result_text(block.get("content"))
        step.output = _cut(output)
        step.rev = self._tick()
        step.shown = None
        failed = block.get("is_error") is True
        if not failed and step.tool in AGENT_TOOLS and output.startswith(ASYNC_LAUNCH):
            step.background = True  # this is the launch, not the end: see _link
            return
        extra = extra if isinstance(extra, dict) else {}
        task_id = extra.get("backgroundTaskId")
        if not failed and (task_id or (step.tool in SHELL_TOOLS and BACKGROUND_LAUNCH.match(output))):
            if not isinstance(task_id, str):
                named = re.search(r"\bID: ([\w-]+)", output)
                task_id = named[1] if named else ""
            step.status, step.task_id = "background", task_id
            if task_id in self.notices:
                self._end(step, *self.notices[task_id])
            return
        self._end(step, "failed" if failed else "ok", at)
        # A task stopped by hand may leave no notice.
        stopped = extra.get("task_id")
        if not failed and isinstance(stopped, str) and str(extra.get("message")).startswith("Successfully stopped task"):
            self.notices[stopped] = ("stopped", at)
            self._settle(stopped, "stopped", at)


@dataclass
class _Session:
    """One main transcript and its subagents, kept or dropped together."""

    parsers: dict[Path, _Parser] = field(default_factory=dict)
    metas: dict[Path, dict[str, Any]] = field(default_factory=dict)  # last readable


class ActivityStore:
    def __init__(self, projects_root: Path, max_parsers: int = 64) -> None:
        self.projects_root = Path(projects_root)
        self.max_parsers = max_parsers
        self._id = secrets.token_hex(4)
        self._rev = 0
        self._sessions: OrderedDict[Path, _Session] = OrderedDict()  # by main path
        # Main path -> (inode, size read, time it began), so it is read once.
        self._began: dict[Path, tuple[int, int, float | None]] = {}
        self._lock = threading.Lock()

    def steps(
        self, taskdir: str, *, since: str = "", agent: str = "",
        started: float | None = None, ended: float | None = None,
    ) -> dict[str, Any]:
        """started and ended bound the run (epoch seconds); other runs share taskdir."""
        with self._lock:
            view = self._view(taskdir, agent, started, ended)
            if view is None:
                return {"available": False, "session": "", "other_sessions": 0,
                        "cursor": "", "reset": True, "steps": []}
            parser, session, others = view
            prefix = f"{self._id}:{session}/{agent}:" if agent else f"{self._id}:{session}:"
            after = None
            if since.startswith(prefix):
                try:
                    after = int(since[len(prefix):])
                except ValueError:
                    pass
            reset = after is None or not parser.base <= after <= self._rev
            steps = [s.public() for s in parser.steps.values() if reset or s.rev > after]
            return {"available": True, "session": session, "other_sessions": others,
                    "cursor": f"{prefix}{self._rev}", "reset": reset,
                    "steps": sorted(steps, key=lambda step: step["seq"])}

    def detail(
        self, taskdir: str, step_id: str, *, agent: str = "",
        started: float | None = None, ended: float | None = None,
    ) -> dict[str, str] | None:
        with self._lock:
            view = self._view(taskdir, agent, started, ended)
            step = view[0].steps.get(step_id) if view else None
            return {"input": step.input, "output": step.output} if step else None

    def _tick(self) -> int:
        self._rev += 1
        return self._rev

    def _view(
        self, taskdir: str, agent: str, started: float | None, ended: float | None
    ) -> tuple[_Parser, str, int] | None:
        """The up-to-date parser for the run's newest session, or one of its subagents."""
        if not taskdir:
            return None
        mains: list[tuple[int, str, Path]] = []
        try:
            paths = list(transcript_dir(taskdir, self.projects_root).iterdir())
        except (OSError, ValueError):
            paths = []
        for path in paths:
            try:
                if path.suffix == ".jsonl" and path.is_file():
                    stat = path.stat()
                    if self._in_window(path, stat, started, ended):
                        mains.append((stat.st_mtime_ns, path.name, path))
            except OSError:
                continue
        if not mains:
            return None
        main = max(mains)[2]
        subagents = self._subagents(main)
        if agent and agent not in subagents:
            return None
        session = self._sessions.setdefault(main, _Session())
        self._sessions.move_to_end(main)
        parser = self._parser(session, subagents[agent] if agent else main)
        if agent:
            # What a subagent started is often reported only in the main transcript.
            for task_id, notice in self._parser(session, main).notices.items():
                parser.notices[task_id] = notice
                parser._settle(task_id, *notice)
        self._link(session, parser, subagents)
        # The session just viewed stays whole, even if it alone is over the budget.
        while len(self._sessions) > 1 and sum(len(s.parsers) for s in self._sessions.values()) > self.max_parsers:
            self._sessions.popitem(last=False)
        return parser, main.stem, len(mains) - 1

    def _in_window(self, path: Path, stat: os.stat_result, started: float | None, ended: float | None) -> bool:
        if started is not None and stat.st_mtime < started - WINDOW_SLACK_S:
            return False
        late = ended is not None and stat.st_mtime > ended + WINDOW_SLACK_S
        if started is None and not late:
            return True
        # An earlier run's worker may still be writing, and a later run's writes
        # after this one ended: when the transcript began tells them apart.
        inode, size, began = self._began.get(path, (None, 0, None))
        if inode != stat.st_ino or (began is None and size != stat.st_size):
            began = _first_timestamp(path)
            self._began[path] = (stat.st_ino, stat.st_size, began)
        if began is None:  # no record yet says
            return not late
        if started is not None and began < started - WINDOW_SLACK_S:
            return False
        return not late or began <= ended + WINDOW_SLACK_S

    def _subagents(self, main: Path) -> dict[str, Path]:
        try:
            return {
                path.stem.removeprefix("agent-"): path
                for path in (main.with_suffix("") / "subagents").iterdir()
                if path.name.startswith("agent-") and path.suffix == ".jsonl"
            }
        except OSError:
            return {}

    def _parser(self, session: _Session, path: Path) -> _Parser:
        parser = session.parsers.get(path)
        if parser is None:
            parser = session.parsers[path] = _Parser(path, self._tick)
        parser.refresh()
        return parser

    def _link(self, session: _Session, parser: _Parser, subagents: dict[str, Path]) -> None:
        """Attach each subagent to the step that started it."""
        launched: dict[str, tuple[str, Path, bool]] = {}
        for agent, path in subagents.items():
            meta = _read_meta(path.with_suffix(".meta.json"))
            if meta is None:  # missing, or caught half written
                meta = session.metas.get(path, {})
            else:
                session.metas[path] = meta
            step_id = meta.get("toolUseId")
            if isinstance(step_id, str):
                launched[step_id] = (agent, path, meta.get("finished") is True)
        for step in parser.steps.values():
            if step.tool not in AGENT_TOOLS:
                continue
            status, duration_s, agent_id, latest = step.status, step.duration_s, None, None
            if step.id in launched:
                agent_id, path, finished = launched[step.id]
                sub = self._parser(session, path)
                finished = finished or sub.ended
                if step.background and finished:
                    status = "ok"
                # A subagent stopped from outside writes no end of its own. One
                # that has written since its notice was resumed and runs again.
                notice = parser.notices.get(agent_id) if step.background and not sub.ended else None
                if notice and (notice[1] is None or (sub.last_at or 0) <= notice[1] + WINDOW_SLACK_S):
                    status, finished = notice[0], False
                    if notice[1] is not None and step.at is not None:
                        duration_s = round(max(0.0, notice[1] - step.at), 3)
                if status == "running":
                    newest = next(reversed(sub.steps.values()), None)
                    if newest:
                        verb = LATEST_VERBS.get(newest.kind)
                        latest = f"{verb} {newest.summary}" if verb else newest.summary
                elif finished and sub.last_at is not None and step.at is not None:
                    duration_s = round(max(0.0, sub.last_at - step.at), 3)
            shown = (status, duration_s, agent_id, latest)
            if shown != (step.shown or (step.status, step.duration_s, None, None)):
                step.rev = self._tick()
            step.shown = shown
