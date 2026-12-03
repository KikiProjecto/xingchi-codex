"""Invocation-local lifecycle events for automatic recovery from session limits.

Only actual failed model requests can initiate a rollover. Chat text, tool output,
ordinary completion, Ctrl-C, authentication errors and account limits cannot.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from time import monotonic, perf_counter_ns
import tomllib
from uuid import uuid4

from xingchi_history import remember_parent, thread_id


LIMIT = re.compile(r"\b(session_(?:turn|request)_limit_exceeded)\b")
EVENTS = ("SessionStart", "UserPromptSubmit", "PostModelRequest", "Interrupt")


def event_order(record):
    # On a clock tie, completion/cancellation must win over a cap, and an
    # interrupt must win over a submission. Random filenames carry no order.
    priority = {"SessionStart": 0, "UserPromptSubmit": 1,
                "PostModelRequest": 2, "Interrupt": 4}[record["event"]]
    if record["event"] == "PostModelRequest" and record.get("status") in ("completed", "cancelled"):
        priority = 3
    return record["timestamp_ns"], priority


def record_event():
    """A hook writes metadata only, never prompts, credentials or model output."""
    # A high-resolution monotonic clock shared across hook processes. Older
    # Windows Python versions use a coarse tick clock for monotonic_ns().
    # Stamp before input/publication, which can finish after a later hook.
    timestamp = perf_counter_ns()
    directory = os.environ.get("XINGCHI_INHERIT_EVENTS")
    if not directory:
        return
    event = json.load(sys.stdin)
    if not isinstance(event, dict) or event.get("agent_id") or event.get("agent_type"):
        return  # Subagents must not switch the parent's foreground chat.
    id_ = thread_id(event.get("session_id"))
    name = event.get("hook_event_name")
    if not id_ or name not in EVENTS:
        return
    record = {key: event[key] for key in ("cwd", "model", "turn_id", "source")
              if isinstance(event.get(key), str)}
    record.update(session_id=id_, event=name, timestamp_ns=timestamp)
    if name == "PostModelRequest":
        status = event.get("status")
        match = LIMIT.search(str(event.get("error") or "")) if status == "failed" else None
        record.update(status=status, limit=match[1] if match else None)
    path = Path(directory) / (uuid4().hex + ".json")
    temporary = path.with_suffix(".tmp")
    # Publish complete records; readers never consume a half-written event.
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(record, stream)
    os.replace(temporary, path)


def hook_options(runner: Path, options: list[str], codex_home: Path) -> list[str]:
    """Append our hooks to existing config hooks; project/plugin hooks still load."""
    settings = {}
    paths = [codex_home / "config.toml"]
    for index, arg in enumerate(options[:-1]):
        if arg in {"-p", "--profile"}:
            paths.append(codex_home / (options[index + 1] + ".config.toml"))
    for path in paths:
        try:
            settings.update(tomllib.loads(path.read_text(encoding="utf-8")).get("hooks", {}))
        except FileNotFoundError:
            pass
    # Also retain explicit invocation-local hook arrays in both CLI forms.
    previous = iter(options)
    for arg in previous:
        if arg in {"-c", "--config"}:
            setting = next(previous, "")
        elif arg.startswith("--config="):
            setting = arg[len("--config="):]
        elif arg.startswith("-c") and len(arg) > 2:
            setting = arg[2:].removeprefix("=")
        else:
            continue
        key, separator, _ = setting.partition("=")
        key = key.strip()
        if separator and (key == "hooks" or key.startswith("hooks.")):
            value = tomllib.loads(setting).get("hooks", {})
            if not isinstance(value, dict):
                raise ValueError("hooks must be a table")
            if key == "hooks":
                settings = value
            else:
                settings.update(value)
    command = shlex.join([sys.executable, str(runner), "--inherit-event"])
    windows = "& " + " ".join("'" + value.replace("'", "''") + "'"
                               for value in [sys.executable, str(runner), "--inherit-event"])
    result = ["--enable", "hooks", "--dangerously-bypass-hook-trust"]
    for event in EVENTS:
        existing = settings.get(event, [])
        if not isinstance(existing, list):
            raise ValueError(f"hooks.{event} must be a list")
        # Include cold PowerShell/Python startup on Windows runners. Codex
        # caps Interrupt hooks at three seconds; other events can use ten.
        timeout = 3 if event == "Interrupt" else 10
        handler = {"type": "command", "command": command, "commandWindows": windows, "timeout": timeout}
        # JSON objects are not TOML inline tables. Encode values recursively.
        value = [*existing, {"hooks": [handler]}]
        result.extend(["-c", "hooks." + event + "=" + toml_value(value)])
    return result


def toml_value(value):
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + "=" + toml_value(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(toml_value(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


class AutoInherit:
    """Track one foreground child generation, with bounded repeated failures."""

    def __init__(self, directory: Path, cwd: Path):
        self.root, self.directory, self.cwd = directory, directory, cwd.resolve()
        self.id = None
        self.model = None
        self.pending = None
        self.ready_at = 0.0
        self.failures = 0
        self.blocked = False
        self.seen = set()
        self.source = None
        self.cancelled = False
        self.retries = 0
        self.cancelled_at = -1
        self.submitted_at = -1
        self.latest_request = (-1, -1)
        self.candidate = None
        self.unbound = []
        self.registered = set()
        self.registration_at = -1
        self.reserved = False

    def new_child(self, source=None):
        self.id, self.model, self.pending = None, None, None
        self.source = source
        self.seen.clear()
        self.retries = 0
        self.cancelled = False
        self.cancelled_at = -1
        self.submitted_at = -1
        self.latest_request = (-1, -1)
        self.candidate = None
        self.unbound.clear()
        self.registered.clear()
        self.registration_at = -1
        self.reserved = False
        self.directory = self.root / uuid4().hex
        self.directory.mkdir(mode=0o700)
        return str(self.directory)

    def register(self, record):
        """Follow native foreground transitions without reviving stale chats."""
        id_, timestamp = record["session_id"], record["timestamp_ns"]
        initial = self.id is None
        if not initial:
            source = record.get("source")
            if (id_ == self.id or timestamp <= self.registration_at
                    or source not in {"startup", "clear", "resume", "fork"}
                    or (id_ in self.registered and source != "resume")):
                return
        if initial and self.source and id_ != self.source:
            try:
                remember_parent(id_, self.source, self.cwd)
            except (OSError, ValueError) as exc:
                self.blocked = True
                raise RuntimeError(f"could not preserve the history chain: {exc}") from exc
        if not initial:
            self.pending, self.candidate = None, None
            self.cancelled, self.blocked = False, False
            self.cancelled_at, self.submitted_at = -1, -1
            self.latest_request = (-1, -1)
            self.failures, self.retries = 0, 0
            self.reserved = False
            self.seen.clear()
        self.id = id_
        self.model = record.get("model") or (self.model if initial else None)
        self.source = None
        self.registered.add(id_)
        self.registration_at = timestamp

    def poll(self, now=None):
        now = monotonic() if now is None else now
        records, self.unbound = self.unbound, []
        for path in self.directory.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                path.unlink()
                if (not isinstance(record, dict) or record.get("agent_id")
                        or record.get("agent_type")):
                    continue
                cwd = record.get("cwd")
                if (not isinstance(cwd, str) or not Path(cwd).is_absolute()
                        or Path(cwd).resolve() != self.cwd):
                    continue
                id_ = thread_id(record.get("session_id"))
                timestamp = record.get("timestamp_ns")
                if (not id_ or record.get("event") not in EVENTS
                        or type(timestamp) is not int or timestamp < 0):
                    continue
                if record.get("turn_id") is not None and not isinstance(record["turn_id"], str):
                    continue
                record["session_id"] = id_
                records.append(record)
            except (OSError, ValueError, TypeError):
                continue
        records.sort(key=event_order)
        # SessionStart hooks can finish after their first request hook. Select
        # the latest genuine foreground transition, then replay its events.
        for record in records:
            if record["event"] == "SessionStart":
                self.register(record)
        if self.id is None:
            self.unbound = records
            return None
        for record in records:
            if record["event"] == "SessionStart":
                continue
            if record["session_id"] != self.id:
                if record["session_id"] not in self.registered:
                    self.unbound.append(record)
                continue
            if record["event"] == "UserPromptSubmit":
                self.submitted_at = max(self.submitted_at, record["timestamp_ns"])
                self.cancelled = self.submitted_at <= self.cancelled_at
            elif record["event"] == "Interrupt":
                self.cancel(record["timestamp_ns"])
            elif record["event"] == "PostModelRequest":
                if record.get("status") == "cancelled":
                    self.cancel(record["timestamp_ns"])
                order = event_order(record)
                if order <= self.latest_request:
                    continue  # A late old failure must not undo a newer success.
                self.latest_request = order
                self.model = record.get("model") or self.model
                if record.get("status") == "completed":
                    self.failures, self.pending, self.blocked = 0, None, False
                    self.reserved = False
                    self.candidate = None
                elif record.get("status") == "cancelled":
                    self.candidate = None
                elif record.get("status") == "failed" and record.get("limit") in (
                        "session_turn_limit_exceeded", "session_request_limit_exceeded"):
                    self.candidate = record
                elif record.get("status") == "failed":
                    self.pending, self.candidate = None, None
                    if self.reserved:
                        self.failures = max(0, self.failures - 1)
                        self.reserved = False
        # A cap may publish before the genuinely newer submission that resumes
        # after Ctrl-C. Retain it until that submission arrives, or a later
        # completion/cancellation supersedes it; never resume a pre-cancel cap.
        if (self.candidate and not self.pending and not self.blocked
                and not self.cancelled and not self.reserved):
            timestamp = self.candidate["timestamp_ns"]
            key = (self.id, self.candidate.get("turn_id"))
            if (timestamp > self.cancelled_at and key not in self.seen
                    and (self.cancelled_at < 0 or self.submitted_at <= timestamp)):
                self.seen.add(key)
                self.pending = self.id
                # Let the failed request and its turn finish persisting.
                self.ready_at = now + min(2 ** self.failures, 8)
        if self.pending and now >= self.ready_at:
            id_, self.pending = self.pending, None
            if self.failures >= 3:
                self.blocked = True
                raise RuntimeError("three fresh sessions hit a limit before a successful request; "
                                   "automatic inheritance paused to avoid an endless restart loop")
            self.failures += 1
            self.reserved = True
            return id_
        return None

    def can_handoff(self, id_):
        """A prepared command is usable only while this cap is still active."""
        return bool(self.id == id_ and not self.cancelled and not self.blocked
                    and self.candidate is not None
                    and self.candidate["timestamp_ns"] > self.cancelled_at)

    def cancel(self, timestamp_ns=None):
        timestamp = perf_counter_ns() if timestamp_ns is None else timestamp_ns
        self.cancelled_at = max(self.cancelled_at, timestamp)
        self.cancelled = self.submitted_at <= self.cancelled_at
        # An old hook published late must not cancel a newer submitted turn.
        if (self.cancelled or (self.candidate is not None
                              and self.candidate["timestamp_ns"] <= self.cancelled_at)):
            self.pending = None
            if self.reserved:
                self.failures = max(0, self.failures - 1)
                self.reserved = False

    def retry(self, id_, now=None):
        """A busy history store must not silently abandon an otherwise valid cap."""
        self.retries += 1
        if self.reserved:
            self.failures = max(0, self.failures - 1)
            self.reserved = False
        if self.retries >= 3:
            self.blocked = True
            raise RuntimeError("saved history could not be opened after three attempts; "
                               "the original session is retained for manual /inherit")
        self.pending = id_
        self.ready_at = (monotonic() if now is None else now) + 2 ** self.retries


@contextmanager
def automatic_inheritance(runner: Path, options: list[str], cwd: Path, env: dict):
    if env.get("XINGCHI_AUTO_INHERIT", "1") == "0":
        yield None, [], env
        return
    codex_home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    with tempfile.TemporaryDirectory(prefix="xingchi-inherit-") as directory:
        child_env = {**env, "XINGCHI_INHERIT_EVENTS": directory}
        yield AutoInherit(Path(directory), cwd), hook_options(runner, options, codex_home), child_env
