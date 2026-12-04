"""Protocol-level recovery tests; no network or credentials required."""

from pathlib import Path
import json
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from xingchi_appserver import AppServerBridge, Continuations, MAX_HANDOFFS, is_session_limit, stdio_app_server

PUBLIC = "10000000-0000-0000-0000-000000000001"
OTHER = "20000000-0000-0000-0000-000000000002"
FRESH = "30000000-0000-0000-0000-000000000003"
LIMIT = {"message": json.dumps({"error": {"code": "session_turn_limit_exceeded"}})}


class AppServerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name).resolve()
        self.sent, self.emitted, self.logs = [], [], []
        self.store = Continuations(self.cwd / "routes")
        self.bridge = AppServerBridge(self.sent.append, self.emitted.append, Path("runner.py"),
                                      self.store, self.logs.append)

    def reply(self, request, result=None, error=None):
        self.bridge.server({"id": request["id"], **({"error": error} if error else {"result": result})})

    def start(self, public=PUBLIC):
        self.bridge.client({"id": 1, "method": "thread/start", "params": {
            "cwd": str(self.cwd), "sandbox": "read-only", "approvalPolicy": "on-request",
            "baseInstructions": "Original agent instructions", "developerInstructions": "Agent-specific tools",
            "config": {"mcp_servers.other": {"command": "existing-tool"}}, "model": "selected-model"}})
        self.reply(self.sent[-1], {"thread": {"id": public, "cwd": str(self.cwd), "ephemeral": False},
                                   "cwd": str(self.cwd), "model": "selected-model",
                                   "sandbox": {"type": "readOnly"}, "approvalPolicy": "on-request"})
        self.bridge.client({"id": 2, "method": "turn/start", "params": {
            "threadId": public, "effort": "high", "input": [{"type": "text", "text": "Pending task"}]}})
        self.reply(self.sent[-1], {"turn": {"id": "original-turn", "status": "inProgress"}})
        self.bridge.server({"method": "turn/started", "params": {
            "threadId": public, "turn": {"id": "original-turn", "status": "inProgress"}}})

    def cap(self, public=PUBLIC, error=LIMIT):
        self.bridge.server({"method": "error", "params": {
            "threadId": public, "turnId": "original-turn", "error": error, "willRetry": False}})
        terminal = {"method": "turn/completed", "params": {"threadId": public, "turn": {
            "id": "original-turn", "status": "failed", "error": error}}}
        self.bridge.server(terminal)
        return terminal

    def finish_handoff(self, source=PUBLIC, fresh=FRESH):
        self.assertEqual(self.sent[-1]["method"], "thread/read")
        self.reply(self.sent[-1], {"thread": {"id": source, "cwd": str(self.cwd)}})
        self.assertEqual(self.sent[-1]["method"], "thread/start")
        self.reply(self.sent[-1], {"thread": {"id": fresh}})
        self.assertEqual(self.sent[-1]["method"], "turn/start")
        self.reply(self.sent[-1], {"turn": {"id": "replacement-turn", "status": "inProgress"}})

    def test_handoff_preserves_configuration_ids_and_next_client_requests(self):
        self.start()
        self.emitted.clear()
        self.cap()
        self.assertEqual(self.emitted, [])
        self.reply(self.sent[-1], {"thread": {"id": PUBLIC, "cwd": str(self.cwd)}})
        settings = self.sent[-1]["params"]
        self.assertEqual(settings["sandbox"], "read-only")
        self.assertEqual(settings["approvalPolicy"], "on-request")
        self.assertEqual(settings["baseInstructions"], "Original agent instructions")
        self.assertEqual(settings["developerInstructions"], "Agent-specific tools")
        self.assertEqual(settings["model"], "selected-model")
        self.assertIn("mcp_servers.other", settings["config"])
        self.assertIn(PUBLIC, settings["config"]["mcp_servers.xingchi_inherit"]["args"])
        self.reply(self.sent[-1], {"thread": {"id": FRESH}})
        self.assertEqual(self.sent[-1]["params"]["effort"], "high")
        self.reply(self.sent[-1], {"turn": {"id": "replacement-turn"}})
        self.bridge.server({"method": "turn/started", "params": {
            "threadId": FRESH, "turn": {"id": "replacement-turn"}}})
        self.assertEqual(self.emitted, [], "Do not start a second visible turn")
        tool = {"method": "item/tool/call", "id": 12, "params": {"threadId": FRESH,
                "turnId": "replacement-turn", "arguments": {"threadId": FRESH, "text": FRESH}}}
        self.bridge.server(tool)
        self.assertEqual(self.emitted[-1]["params"]["threadId"], PUBLIC)
        self.assertEqual(self.emitted[-1]["params"]["turnId"], "original-turn")
        self.assertEqual(self.emitted[-1]["params"]["arguments"], tool["params"]["arguments"])
        self.bridge.client({"id": 12, "result": {"success": True}})
        self.assertEqual(self.sent[-1], {"id": 12, "result": {"success": True}})
        self.bridge.client({"id": 3, "method": "turn/steer", "params": {
            "threadId": PUBLIC, "expectedTurnId": "original-turn", "input": []}})
        self.assertEqual(self.sent[-1]["params"]["threadId"], FRESH)
        self.assertEqual(self.sent[-1]["params"]["expectedTurnId"], "replacement-turn")
        self.reply(self.sent[-1], {"turnId": "replacement-turn"})
        self.assertEqual(self.emitted[-1]["result"]["turnId"], "original-turn")
        self.bridge.server({"method": "turn/completed", "params": {
            "threadId": FRESH, "turn": {"id": "replacement-turn", "status": "completed"}}})
        self.assertEqual(self.emitted[-1]["params"]["turn"]["id"], "original-turn")
        self.assertEqual(self.store.resolve(PUBLIC), FRESH)

    def test_rate_limits_auth_and_unknown_errors_are_not_session_caps(self):
        for error in ({"message": "401 unauthorized"}, {"message": "429 rate limit"},
                      {"message": "insufficient_quota"}, {"message": "context_length_exceeded"},
                      {"message": "generic upstream_error"}):
            with self.subTest(error=error):
                self.start()
                self.emitted.clear()
                count = len(self.sent)
                terminal = self.cap(error=error)
                self.assertEqual(self.emitted[-1], terminal)
                self.assertEqual(len(self.sent), count)
        self.assertTrue(is_session_limit({"code": "session_request_limit_exceeded"}))
        self.assertFalse(is_session_limit({"code": "not_session_turn_limit_exceeded"}))

    def test_other_agent_keeps_streaming_while_one_recovers(self):
        self.start()
        self.start(OTHER)
        self.cap(PUBLIC)
        notification = {"method": "item/agentMessage/delta", "params": {
            "threadId": OTHER, "turnId": "original-turn", "delta": "Other agent is running"}}
        self.bridge.server(notification)
        self.assertEqual(self.emitted[-1], notification)
        self.finish_handoff()
        self.assertEqual(self.bridge.sessions[OTHER].actual, OTHER)

    def test_retry_budget_is_bounded_and_reset_for_the_next_user_turn(self):
        self.start()
        self.bridge.sessions[PUBLIC].work.attempts = MAX_HANDOFFS
        count = len(self.sent)
        terminal = self.cap()
        self.assertEqual(self.emitted[-1], terminal)
        self.assertEqual(len(self.sent), count)
        self.bridge.client({"id": 3, "method": "turn/start", "params": {"threadId": PUBLIC, "input": []}})
        self.assertEqual(self.bridge.sessions[PUBLIC].work.attempts, 0)

    def test_wrong_directory_and_history_errors_restore_original_failure(self):
        self.start()
        terminal = self.cap()
        self.reply(self.sent[-1], {"thread": {"id": PUBLIC, "cwd": str(self.cwd / "other")}})
        self.assertEqual(self.emitted[-1], terminal)
        self.assertIsNone(self.bridge.sessions[PUBLIC].work)

    def test_handoff_timeout_surfaces_failure_without_blocking_other_requests(self):
        self.start()
        terminal = self.cap()
        self.bridge.tick(float("inf"))
        self.assertEqual(self.emitted[-1], terminal)
        self.assertFalse(self.bridge.pending)

    def test_interrupt_during_handoff_does_not_restart_the_work(self):
        self.start()
        self.cap()
        check = self.sent[-1]
        self.bridge.client({"id": "cancel", "method": "turn/interrupt", "params": {
            "threadId": PUBLIC, "turnId": "original-turn"}})
        self.assertEqual(self.emitted[-1], {"id": "cancel", "result": {}})
        self.reply(check, {"thread": {"id": PUBLIC, "cwd": str(self.cwd)}})
        self.assertEqual(self.sent[-1], check)
        self.assertEqual(self.emitted[-1]["params"]["turn"]["status"], "interrupted")

    def test_direct_rpc_session_limit_is_recovered(self):
        self.start()
        self.bridge.sessions[PUBLIC].work = None
        self.bridge.client({"id": "direct", "method": "turn/start", "params": {
            "threadId": PUBLIC, "input": [{"type": "text", "text": "task"}]}})
        self.reply(self.sent[-1], error=LIMIT)
        self.finish_handoff()
        self.assertEqual(self.emitted[-1]["id"], "direct")
        self.assertIn("result", self.emitted[-1])

    def test_restart_resolves_private_pointer_without_storing_credentials_or_prompts(self):
        self.store.save(PUBLIC, FRESH)
        self.assertEqual(json.loads(self.store.path(PUBLIC).read_text()), {"threadId": FRESH})
        self.bridge.client({"id": 9, "method": "thread/resume", "params": {"threadId": PUBLIC}})
        self.assertEqual(self.sent[-1]["params"]["threadId"], FRESH)
        self.reply(self.sent[-1], {"thread": {"id": FRESH, "cwd": str(self.cwd)}, "cwd": str(self.cwd)})
        self.assertEqual(self.emitted[-1]["result"]["thread"]["id"], PUBLIC)
        for value in ("{}", "[]", '{"threadId":"not-an-id"}'):
            self.store.path(PUBLIC).write_text(value)
            with self.assertRaises(ValueError):
                self.store.resolve(PUBLIC)
        self.bridge = AppServerBridge(self.sent.append, self.emitted.append, Path("runner.py"),
                                      self.store, self.logs.append)
        self.bridge.client({"id": 10, "method": "thread/resume", "params": {"threadId": PUBLIC}})
        self.assertIn("error", self.emitted[-1])
        self.bridge.client({"id": 11, "method": "model/list", "params": {}})
        self.assertEqual(self.sent[-1]["method"], "model/list")

    def test_accepted_steering_is_included_in_the_handoff(self):
        self.start()
        self.bridge.client({"id": 8, "method": "turn/steer", "params": {
            "threadId": PUBLIC, "expectedTurnId": "original-turn",
            "input": [{"type": "text", "text": "New user direction"}]}})
        self.reply(self.sent[-1], {"turnId": "original-turn"})
        self.cap()
        self.finish_handoff()
        retry = next(r for r in reversed(self.sent) if r["method"] == "turn/start")
        self.assertIn("New user direction", json.dumps(retry["params"]["input"]))

    def test_protocol_detection_does_not_intercept_help_schemas_or_other_transports(self):
        for args in (["app-server"], ["-c", "model=x", "app-server", "--listen", "stdio://"],
                     ["app-server", "--listen=stdio://"]):
            self.assertTrue(stdio_app_server(args), args)
        for args in (["exec", "app-server"], ["app-server", "--help"],
                     ["app-server", "generate-json-schema", "--out", "/tmp/schema"],
                     ["app-server", "--listen", "ws://127.0.0.1:4500"], ["--help"]):
            self.assertFalse(stdio_app_server(args), args)
