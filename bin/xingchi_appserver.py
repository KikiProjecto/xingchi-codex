"""Keep stdio app-server clients connected across Xingchi session limits.

Only the two explicit session-cap errors trigger recovery. A fresh thread reads
the saved source through the same read-only MCP tool used by /inherit. OpenBot
keeps its public thread and in-flight turn IDs while the backend IDs change.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import json
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic
from uuid import uuid4

from xingchi_history import history_mcp_config, inherit_prompt, thread_id


SESSION_LIMIT = re.compile(r"\b(?:session_turn_limit_exceeded|session_request_limit_exceeded)\b")
MAX_HANDOFFS = 3
RPC_TIMEOUT = 20


def is_session_limit(error) -> bool:
    return bool(SESSION_LIMIT.search(json.dumps(error, ensure_ascii=False)))


def stdio_app_server(args: list[str]) -> bool:
    """Match an actual app-server invocation, excluding schema/help commands."""
    values = {"-c", "--config", "-m", "--model", "-p", "--profile", "-C", "--cd",
              "--enable", "--disable"}
    remaining = iter(args)
    for arg in remaining:
        if arg in values:
            next(remaining, None)
        elif arg.startswith("-"):
            if arg in {"--help", "-h", "--version", "-V"}:
                return False
        else:
            if arg != "app-server":
                return False
            tail = list(remaining)
            for index, value in enumerate(tail):
                if value in {"--help", "-h", "generate-ts", "generate-json-schema"}:
                    return False
                if value == "--listen" and (index + 1 == len(tail) or tail[index + 1] != "stdio://"):
                    return False
                if value.startswith("--listen=") and value != "--listen=stdio://":
                    return False
            return True
    return False


class Continuations:
    """One atomic pointer per public thread; never save prompts or credentials."""

    def __init__(self, root: Path):
        self.root = root

    def path(self, public: str) -> Path:
        if thread_id(public) != public:
            raise ValueError("invalid continuation session ID")
        return self.root / (public + ".json")

    def resolve(self, public: str) -> str:
        if thread_id(public) != public:
            return public
        try:
            data = json.loads(self.path(public).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return public
        if (not isinstance(data, dict) or not isinstance(data.get("threadId"), str)
                or thread_id(data["threadId"]) != data["threadId"]):
            raise ValueError("invalid continuation pointer; see the OpenBot recovery guide")
        return data["threadId"]

    def save(self, public: str, actual: str):
        if thread_id(actual) != actual:
            raise ValueError("invalid replacement session ID")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"threadId": actual}, stream)
        try:
            temporary.replace(self.path(public))
        finally:
            temporary.unlink(missing_ok=True)


@dataclass
class Work:
    params: dict
    logical: str | None = None
    actual: str | None = None
    attempts: int = 0
    failure: dict | None = None
    recovering: bool = False
    cancelled: bool = False
    request_id: object = None
    checkpoint: str | None = None


@dataclass
class Session:
    public: str
    actual: str
    settings: dict = field(default_factory=dict)
    work: Work | None = None


class AppServerBridge:
    def __init__(self, send, emit, runner: Path, continuations: Continuations, diagnostic=None):
        self.send = send
        self.emit = emit
        self.runner = runner
        self.continuations = continuations
        self.diagnostic = diagnostic or (lambda text: print(text, file=sys.stderr, flush=True))
        self.sessions: dict[str, Session] = {}
        self.physical: dict[str, Session] = {}
        self.pending = {}
        self.prefix = "xingchi-" + uuid4().hex + "-"
        self.sequence = 0

    def rpc(self, method, params, callback, internal=False):
        self.sequence += 1
        id_ = self.prefix + str(self.sequence)
        self.pending[id_] = (callback, monotonic() + RPC_TIMEOUT if internal else None)
        self.send({"id": id_, "method": method, "params": params})

    def tick(self, now=None):
        now = monotonic() if now is None else now
        for id_, (callback, deadline) in list(self.pending.items()):
            if deadline is not None and now >= deadline:
                del self.pending[id_]
                callback({"error": {"code": -32000, "message": "Xingchi continuation timed out"}})

    def outward(self, message, session_hint=None):
        # Rewrite protocol IDs only. Tool arguments, text, cursors and arbitrary
        # strings can contain IDs and must never be recursively substituted.
        result = deepcopy(message)
        for container in (result.get("params"), result.get("result")):
            if not isinstance(container, dict):
                continue
            thread = container.get("thread")
            actual = container.get("threadId") or (thread.get("id") if isinstance(thread, dict) else None)
            session = self.physical.get(actual) or session_hint
            if not session:
                continue
            if "threadId" in container:
                container["threadId"] = session.public
            if isinstance(thread, dict):
                thread["id"] = session.public
            work = session.work
            if work and work.logical and work.actual:
                for key in ("turnId", "expectedTurnId"):
                    if container.get(key) == work.actual:
                        container[key] = work.logical
                turn = container.get("turn")
                if isinstance(turn, dict):
                    for key in ("id", "rootTurnId"):
                        if turn.get(key) == work.actual:
                            turn[key] = work.logical
        return result

    def remember(self, public, params, response):
        data = response.get("result", {})
        thread = data.get("thread", {})
        actual = thread.get("id")
        if not actual:
            return
        session = self.sessions.get(public) or Session(public, actual)
        session.actual = actual
        allowed = {"model", "modelProvider", "cwd", "approvalPolicy", "approvalsReviewer",
                   "baseInstructions", "developerInstructions", "config", "personality",
                   "serviceTier", "sandbox", "ephemeral", "dynamicTools"}
        session.settings.update({k: deepcopy(v) for k, v in params.items() if k in allowed and v is not None})
        for key in ("model", "modelProvider", "cwd", "approvalPolicy", "approvalsReviewer", "serviceTier"):
            if data.get(key) is not None:
                session.settings[key] = data[key]
        if data.get("reasoningEffort") is not None:
            session.settings["config"] = {**(session.settings.get("config") or {}),
                                           "model_reasoning_effort": data["reasoningEffort"]}
        sandbox = data.get("sandbox")
        if isinstance(sandbox, dict):
            session.settings["sandbox"] = {"dangerFullAccess": "danger-full-access",
                                            "readOnly": "read-only", "workspaceWrite": "workspace-write"}.get(
                                                sandbox.get("type"), session.settings.get("sandbox"))
        session.settings["ephemeral"] = thread.get("ephemeral", session.settings.get("ephemeral", False))
        self.sessions[public] = session
        self.physical[actual] = session

    def client(self, message):
        method = message.get("method")
        if method is None or "id" not in message:
            self.send(message)  # Includes responses to server-initiated tools.
            return
        params = deepcopy(message.get("params") or {})
        public = params.get("threadId")
        session = self.sessions.get(public)
        if public:
            try:
                params["threadId"] = session.actual if session else self.continuations.resolve(public)
            except (OSError, ValueError):
                self.emit({"id": message["id"], "error": {
                    "code": -32000, "message": "Cannot read this thread's continuation pointer; see openbot-recovery"}})
                return
        if session and session.work:
            work = session.work
            for key in ("turnId", "expectedTurnId"):
                if params.get(key) == work.logical and work.actual:
                    params[key] = work.actual
            if method == "turn/interrupt":
                work.cancelled = True
                if work.recovering:
                    self.emit({"id": message["id"], "result": {}})
                    return  # The pending recovery callback completes cancellation.
            if method in {"turn/start", "turn/steer"} and work.recovering:
                self.emit({"id": message["id"], "error": {
                    "code": -32001, "message": "Session continuation in progress; retry after the active turn"}})
                return
        new_work = method == "turn/start" and session and session.work is None
        if new_work:
            work = Work(deepcopy(params), request_id=message["id"], checkpoint=session.actual)
            session.work = work
            for key in ("model", "cwd", "approvalPolicy", "approvalsReviewer", "serviceTier", "personality"):
                if params.get(key) is not None:
                    session.settings[key] = deepcopy(params[key])
            if params.get("effort") is not None:
                session.settings["config"] = {**(session.settings.get("config") or {}),
                                               "model_reasoning_effort": params["effort"]}
            if isinstance(params.get("sandboxPolicy"), dict):
                session.settings["sandbox"] = {"dangerFullAccess": "danger-full-access", "readOnly": "read-only",
                                                "workspaceWrite": "workspace-write"}.get(
                                                    params["sandboxPolicy"].get("type"), session.settings.get("sandbox"))

        def replied(response):
            if method in {"thread/start", "thread/resume"} and "result" in response:
                id_ = public or response["result"]["thread"]["id"]
                self.remember(id_, params, response)
            if new_work:
                work = session.work
                turn = response.get("result", {}).get("turn", {})
                if turn.get("id"):
                    work.logical = work.actual = turn["id"]
                    work.request_id = None
                elif "error" in response and self.can_recover(session, response["error"]):
                    self.recover(session, response)
                    return
                elif "error" in response:
                    session.work = None
            elif session and session.work and method in {"turn/steer", "turn/start"} and "result" in response:
                session.work.params.setdefault("input", []).extend(deepcopy(params.get("input", [])))
            self.emit(self.outward({**response, "id": message["id"]}, session))

        self.rpc(method, params, replied)

    def can_recover(self, session, error):
        work = session.work
        return (work is not None and not work.cancelled and work.attempts < MAX_HANDOFFS
                and not session.settings.get("ephemeral") and not work.params.get("toolOutput")
                and session.settings.get("sandbox") in {"danger-full-access", "workspace-write", "read-only"}
                and thread_id(session.actual) == session.actual and is_session_limit(error))

    def server(self, message):
        if "method" not in message:
            entry = self.pending.pop(message.get("id"), None)
            if entry:
                entry[0](message)
            return
        params = message.get("params") or {}
        session = self.physical.get(params.get("threadId"))
        work = session.work if session else None
        method = message["method"]
        if session and params.get("threadId") != session.actual:
            return  # Late events from an abandoned backend thread.
        if work and work.recovering and method == "thread/status/changed":
            return
        if work and method == "turn/started":
            turn = params.get("turn") or {}
            work.actual = turn.get("id")
            if work.logical is None:
                work.logical = work.actual
            elif work.recovering or work.actual != work.logical:
                return
        if work and method == "error" and self.can_recover(session, params.get("error")):
            work.failure = message
            return  # Wait for turn/completed before starting another turn.
        if work and method == "turn/completed":
            error = (params.get("turn") or {}).get("error")
            if params.get("turn", {}).get("status") == "failed" and self.can_recover(session, error):
                self.recover(session, message)
                return
            self.emit(self.outward(message))
            session.work = None
            return
        self.emit(self.outward(message))

    def recover(self, session, terminal):
        work = session.work
        work.recovering = True
        work.attempts += 1
        source = session.actual
        # Validate a saved same-directory source before exposing history.
        def checked(response):
            thread = response.get("result", {}).get("thread", {})
            cwd = session.settings.get("cwd")
            if (work.cancelled or "error" in response or thread.get("id") != source
                    or thread.get("ephemeral") or not cwd or not thread.get("cwd")
                    or Path(thread["cwd"]).resolve() != Path(cwd).resolve()):
                self.failed(session, terminal)
                return
            settings = deepcopy(session.settings)
            settings["config"] = dict(settings.get("config") or {})
            settings["config"]["mcp_servers.xingchi_inherit"] = history_mcp_config(
                source, Path(cwd).resolve(), self.runner)
            self.rpc("thread/start", settings, created, internal=True)

        def created(response):
            actual = response.get("result", {}).get("thread", {}).get("id")
            if "error" in response or thread_id(actual) != actual or actual == source:
                self.failed(session, terminal)
                return
            session.actual = actual
            self.physical[actual] = session
            if work.cancelled:
                self.failed(session, terminal)
                return
            retry = deepcopy(work.params)
            for key in ("clientUserMessageId", "parentTurnId", "rootTurnId"):
                retry.pop(key, None)
            retry["threadId"] = actual
            retry["input"] = [{"type": "text", "text": inherit_prompt(source) + " "
                "This is automatic OpenBot session-limit recovery. Reconcile completed actions "
                "before continuing; do not repeat external side effects. The pending input follows."},
                *retry.get("input", [])]
            self.rpc("turn/start", retry, restarted, internal=True)

        def restarted(response):
            turn = response.get("result", {}).get("turn", {})
            if "error" in response or not turn.get("id"):
                if "error" in response and self.can_recover(session, response["error"]):
                    self.recover(session, terminal)
                else:
                    self.failed(session, terminal)
                return
            work.actual = turn["id"]
            work.logical = work.logical or work.actual
            work.recovering = False
            work.checkpoint = session.actual
            try:
                self.continuations.save(session.public, session.actual)
            except (OSError, ValueError):
                self.diagnostic("Xingchi continuation active, but its restart pointer could not be saved.")
            self.diagnostic(f"Xingchi continuation: public={session.public} source={source} "
                            f"replacement={session.actual} attempt={work.attempts}/{MAX_HANDOFFS}")
            if work.request_id is not None:
                self.emit({"id": work.request_id, "result": {"turn": {**turn, "id": work.logical}}})
                work.request_id = None
            if work.cancelled:
                self.rpc("turn/interrupt", {"threadId": session.actual, "turnId": work.actual}, lambda _: None,
                         internal=True)

        self.rpc("thread/read", {"threadId": source, "includeTurns": False}, checked, internal=True)

    def failed(self, session, terminal):
        work = session.work
        session.actual = work.checkpoint or session.actual
        self.diagnostic(f"Xingchi continuation stopped: public={session.public}; "
                        "see openbot-recovery for the manual handoff.")
        if work.cancelled and work.logical:
            self.emit({"method": "turn/completed", "params": {"threadId": session.public, "turn": {
                "id": work.logical, "status": "interrupted", "items": [], "error": None}}})
        elif work.request_id is not None:
            self.emit({"id": work.request_id, "error": terminal.get("error", {
                "code": -32000, "message": "Session limit; automatic continuation failed"})})
        else:
            if work.failure:
                failure = deepcopy(work.failure)
                failure["params"]["threadId"] = session.public
                failure["params"]["turnId"] = work.logical
                self.emit(failure)
            failure = deepcopy(terminal)
            failure["params"]["threadId"] = session.public
            failure["params"]["turn"]["id"] = work.logical
            self.emit(failure)
        session.work = None


def run_app_server(command: list[str] | str, env: dict[str, str], runner: Path) -> int:
    events = Queue()
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")

    def read(stream, side):
        try:
            for line in stream:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("protocol message is not an object")
                events.put((side, message))
        except (OSError, ValueError):
            events.put(("invalid", side))
        finally:
            events.put((side, None))

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          encoding="utf-8", env=env, bufsize=1) as process:
        def send(message):
            process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            process.stdin.flush()

        def emit(message):
            # ASCII JSON escapes also work on Windows' legacy stdout encodings.
            print(json.dumps(message), flush=True)

        home = Path(env.get("CODEX_HOME") or (Path.home() / ".codex"))
        bridge = AppServerBridge(send, emit, runner, Continuations(home / "xingchi-continuations"))
        for stream, side in ((sys.stdin, "client"), (process.stdout, "server")):
            Thread(target=read, args=(stream, side), daemon=True).start()
        try:
            while True:
                try:
                    side, message = events.get(timeout=0.25)
                except Empty:
                    bridge.tick()
                    continue
                if side == "invalid":
                    raise RuntimeError("Invalid JSON in Codex app-server protocol")
                if message is None:
                    break
                if side == "client":
                    bridge.client(message)
                else:
                    bridge.server(message)
                bridge.tick()
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        return process.returncode if process.returncode >= 0 else 1
