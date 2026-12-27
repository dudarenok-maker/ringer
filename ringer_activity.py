"""Read Claude Code's live JSONL transcripts as the steps Ringside shows.

Transcripts are untrusted and are being written while they are read: a missing
file, a half line or an odd record is skipped, never raised.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

DETAIL_LIMIT_BYTES = 20 * 1024
SUMMARY_LIMIT = 200
AGENT_TOOLS = ("Agent", "Task")
ASYNC_LAUNCH = "Async agent launched successfully"

# tool name -> (kind, input keys tried in order for the summary)
TOOL_KINDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "Bash": ("ran", ("description", "command")),
    "PowerShell": ("ran", ("description", "command")),
    "Read": ("read", ("file_path",)),
    "Grep": ("read", ("pattern",)),
    "Glob": ("read", ("pattern",)),
    "Edit": ("edited", ("file_path",)),
    "Write": ("edited", ("file_path",)),
    "NotebookEdit": ("edited", ("notebook_path", "file_path")),
    "Agent": ("other", ("description",)),
    "Task": ("other", ("description",)),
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


def _read_meta(path: Path) -> dict[str, Any]:
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return meta if isinstance(meta, dict) else {}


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
    background: bool = False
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
        self.steps: dict[str, _Step] = {}
        # Cursors older than this revision were issued against other content.
        self.base = self._tick()
        self.ended = False
        self.last_at: float | None = None

    def refresh(self) -> None:
        try:
            size = self.path.stat().st_size
            if size < self.offset:
                self._reset()
            if size == self.offset:
                return
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return
        end = data.rfind(b"\n") + 1
        self.offset += end
        for line in data[:end].split(b"\n"):
            try:
                self._record(json.loads(line))
            except Exception:  # one bad record must not lose the rest
                continue

    def _record(self, record: object) -> None:
        if not isinstance(record, dict) or record.get("type") not in ("user", "assistant"):
            return
        message = record.get("message")
        if not isinstance(message, dict):
            return
        stamp = record.get("timestamp")
        time = _clean(stamp) if isinstance(stamp, str) else ""
        try:
            at = datetime.fromisoformat(time).timestamp()
        except (ValueError, OverflowError, OSError):
            at = None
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
                self._result(block, at)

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

    def _result(self, block: dict[str, Any], at: float | None) -> None:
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
            step.background = True  # only the subagent's own transcript says when it ends
            return
        step.status = "failed" if failed else "ok"
        if at is not None and step.at is not None:
            step.duration_s = round(max(0.0, at - step.at), 3)


class ActivityStore:
    def __init__(self, projects_root: Path, max_parsers: int = 64) -> None:
        self.projects_root = Path(projects_root)
        self.max_parsers = max_parsers
        self._id = secrets.token_hex(4)
        self._rev = 0
        self._parsers: OrderedDict[Path, _Parser] = OrderedDict()
        self._used: set[Path] = set()
        self._lock = threading.Lock()

    def steps(self, taskdir: str, *, since: str = "", agent: str = "") -> dict[str, Any]:
        with self._lock:
            view = self._view(taskdir, agent)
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

    def detail(self, taskdir: str, step_id: str, *, agent: str = "") -> dict[str, str] | None:
        with self._lock:
            view = self._view(taskdir, agent)
            step = view[0].steps.get(step_id) if view else None
            return {"input": step.input, "output": step.output} if step else None

    def _tick(self) -> int:
        self._rev += 1
        return self._rev

    def _view(self, taskdir: str, agent: str) -> tuple[_Parser, str, int] | None:
        """The up-to-date parser for the newest session, or one of its subagents."""
        if not taskdir:
            return None
        mains: list[tuple[int, str, Path]] = []
        try:
            for path in transcript_dir(taskdir, self.projects_root).iterdir():
                if path.suffix == ".jsonl" and path.is_file():
                    mains.append((path.stat().st_mtime_ns, path.name, path))
        except (OSError, ValueError):
            pass
        if not mains:
            return None
        main = max(mains)[2]
        subagents = self._subagents(main)
        if agent and agent not in subagents:
            return None
        self._used = set()
        parser = self._parser(subagents[agent] if agent else main)
        self._link(parser, subagents)
        while len(self._parsers) > max(self.max_parsers, len(self._used)):
            self._parsers.popitem(last=False)
        return parser, main.stem, len(mains) - 1

    def _subagents(self, main: Path) -> dict[str, Path]:
        try:
            return {
                path.stem.removeprefix("agent-"): path
                for path in (main.with_suffix("") / "subagents").iterdir()
                if path.name.startswith("agent-") and path.suffix == ".jsonl"
            }
        except OSError:
            return {}

    def _parser(self, path: Path) -> _Parser:
        parser = self._parsers.get(path)
        if parser is None:
            parser = self._parsers[path] = _Parser(path, self._tick)
        self._parsers.move_to_end(path)
        self._used.add(path)
        parser.refresh()
        return parser

    def _link(self, parser: _Parser, subagents: dict[str, Path]) -> None:
        """Attach each subagent to the step that started it."""
        launched: dict[str, tuple[str, Path, bool]] = {}
        for agent, path in subagents.items():
            meta = _read_meta(path.with_suffix(".meta.json"))
            step_id = meta.get("toolUseId")
            if isinstance(step_id, str):
                launched[step_id] = (agent, path, meta.get("finished") is True)
        for step in parser.steps.values():
            if step.tool not in AGENT_TOOLS:
                continue
            status, duration_s, agent_id, latest = step.status, step.duration_s, None, None
            if step.id in launched:
                agent_id, path, finished = launched[step.id]
                sub = self._parser(path)
                finished = finished or sub.ended
                if step.background and finished:
                    status = "ok"
                if status == "running":
                    newest = next(reversed(sub.steps.values()), None)
                    latest = newest.summary if newest else None
                elif finished and sub.last_at is not None and step.at is not None:
                    duration_s = round(max(0.0, sub.last_at - step.at), 3)
            shown = (status, duration_s, agent_id, latest)
            if shown != (step.shown or (step.status, step.duration_s, None, None)):
                step.rev = self._tick()
            step.shown = shown
