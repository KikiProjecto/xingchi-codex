"""Real Codex + local fake provider: automatic rollover without typed /inherit."""

import importlib.util
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic
import tomllib
import unittest
from unittest.mock import patch

from test_smoke import _Handler, KEY
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
SESSION_LIMIT_CODES = ("session_turn_limit_exceeded", "session_request_limit_exceeded")


class TerminalQueryReplies:
    """Answer complete terminal queries once, retaining only a bounded tail."""

    BUFFER_LIMIT = 32
    REPLIES = {
        b"\x1b[6n": b"\x1b[1;1R",
        b"\x1b[c": b"\x1b[?1;2c",
        b"\x1b[?u": b"\x1b[?0u",
        b"\x1b[?1007$p": b"\x1b[?1007;2$y",
        b"\x1b]11;?\x07": b"\x1b]11;rgb:0000/0000/0000\x1b\\",
        b"\x1b]11;?\x1b\\": b"\x1b]11;rgb:0000/0000/0000\x1b\\",
    }
    QUERIES = re.compile(b"|".join(re.escape(query) for query in REPLIES))

    def __init__(self):
        self.pending = b""

    def feed(self, data):
        pending = self.pending + data
        replies = []
        end = 0
        for match in self.QUERIES.finditer(pending):
            replies.append(self.REPLIES[match[0]])
            end = match.end()
        self.pending = pending[end:][-self.BUFFER_LIMIT:]
        return replies


class TerminalQueryRepliesTests(unittest.TestCase):
    CASES = (
        (b"\x1b[6n", b"\x1b[1;1R"),
        (b"\x1b[c", b"\x1b[?1;2c"),
        (b"\x1b[?u", b"\x1b[?0u"),
        (b"\x1b[?1007$p", b"\x1b[?1007;2$y"),
        (b"\x1b]11;?\x07", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
        (b"\x1b]11;?\x1b\\", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
    )

    def test_every_query_split_position(self):
        for query, reply in self.CASES:
            for split in range(len(query) + 1):
                with self.subTest(query=query, split=split):
                    parser = TerminalQueryReplies()
                    complete = split == len(query)
                    self.assertEqual(parser.feed(b"output" + query[:split]), [reply] if complete else [])
                    self.assertEqual(parser.feed(query[split:] + b"redraw"), [] if complete else [reply])
                    self.assertEqual(parser.feed(b""), [])

    def test_bytewise_queries(self):
        parser = TerminalQueryReplies()
        replies = []
        for byte in b"output" + b"".join(query for query, _ in self.CASES):
            replies.extend(parser.feed(bytes([byte])))
        self.assertEqual(replies, [reply for _, reply in self.CASES])

    def test_coalesced_queries_preserve_order_and_duplicates(self):
        parser = TerminalQueryReplies()
        cases = (*reversed(self.CASES), self.CASES[0], self.CASES[0])
        data = b"redraw".join(query for query, _ in cases)
        self.assertEqual(parser.feed(data), [reply for _, reply in cases])
        self.assertEqual(parser.feed(b"more output"), [])

    def test_completed_queries_are_not_replied_to_again(self):
        parser = TerminalQueryReplies()
        for query, reply in self.CASES:
            with self.subTest(query=query):
                self.assertEqual(parser.feed(query + b"tail"), [reply])
                self.assertEqual(parser.feed(b""), [])
                self.assertEqual(parser.feed(b"redraw"), [])
                self.assertEqual(parser.feed(query), [reply])

    def test_unknown_and_unterminated_queries_are_ignored(self):
        parser = TerminalQueryReplies()
        for data in (b"plain output", b"\x1b[5n", b"\x1b[?1007h",
                     b"\x1b]11;#ffffff\x07", b"\x1b]11;?", b"still unterminated"):
            with self.subTest(data=data):
                self.assertEqual(parser.feed(data), [])

    def test_buffer_is_bounded_and_preserves_split_queries_after_noise(self):
        for query, reply in self.CASES:
            for split in range(1, len(query)):
                with self.subTest(query=query, split=split):
                    parser = TerminalQueryReplies()
                    for _ in range(3):
                        self.assertEqual(parser.feed(b"x" * 4096), [])
                        self.assertLessEqual(len(parser.pending), parser.BUFFER_LIMIT)
                    self.assertEqual(parser.feed(b"y" * 4096 + query[:split]), [])
                    self.assertLessEqual(len(parser.pending), parser.BUFFER_LIMIT)
                    self.assertEqual(parser.feed(query[split:]), [reply])
                    self.assertEqual(parser.pending, b"")


class AutoHandler(_Handler):
    def _record(self):
        if self.command == "POST" and self.path == "/v1/responses":
            id_ = self.headers.get("session-id")
            if id_ not in self.server.ids:
                self.server.ids.append(id_)
            # Each cap code must trigger its own unattended rollover. The
            # third session must still be able to read the original history.
            self.server.limited_session = id_ if len(self.server.ids) <= 2 else ""
            if len(self.server.ids) <= 2:
                code = SESSION_LIMIT_CODES[len(self.server.ids) - 1]
                self.server.session_limit_code = code
                self.server.limit_failures[id_] = code
            if len(self.server.ids) == 3:
                count = sum(r["method"] == "POST" and r["headers"].get("session-id") == id_
                            for r in self.server.requests)
                if count < 2:
                    self.server.call_inherit_tool = True
                    self.server.inherit_tool_arguments = {} if count == 0 else {"session_id": self.server.ids[0]}
        super()._record()

    do_GET = _record
    do_POST = _record


@unittest.skipUnless(shutil.which("codex"), "Codex CLI is not installed")
class AutoSmokeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        (self.home / ".codex").mkdir()
        # These tests exercise inheritance against a loopback provider, not
        # online plugin installation. A startup marketplace clone can outlive
        # Codex and keep index.lock open while Windows removes the test HOME.
        # Seed the isolated config so both the TUI and history app-server
        # inherit the same choice, including after either installer runs.
        config = self.home / ".codex" / "config.toml"
        config.write_text("[features]\nplugins = false\n", encoding="utf-8")

        def assert_offline_plugins():
            settings = tomllib.loads(config.read_text(encoding="utf-8"))
            self.assertIs(settings["features"]["plugins"], False,
                          "both installers must preserve the fixture's offline plugin setting")
            self.assertFalse(
                (config.parent / ".tmp" / "plugins.sync.lock").exists(),
                "the isolated inheritance test attempted an online plugin sync",
            )

        self.addCleanup(assert_offline_plugins)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), AutoHandler)
        self.server.requests, self.server.ids = [], []
        self.server.limit_failures = {}
        self.server.model_ids, self.server.astra_model_ids = ["gpt-6.1-sol"], ["gpt-6-astra"]
        self.server.complete_responses = True
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
                    "CODEX_HOME": str(self.home / ".codex"), "XINGCHI_HOME": str(self.home / ".xingchi"),
                    "XINGCHI_UPSTREAM": f"http://127.0.0.1:{self.server.server_port}/v1",
                    "XINGCHI_API_KEY": KEY, "XINGCHI_ASTRA_API_KEY": "", "XINGCHI_AUTO_INHERIT": "1",
                    "XINGCHI_SKIP_INTEGRATIONS": "1", "XINGCHI_NO_PATH": "1",
                    "XINGCHI_BIN": str(self.home / "bin"), "TERM": "xterm-256color"}
        self.env.pop("XINGCHI_CODEX_BIN", None)
        self.env.pop("XINGCHI_INHERIT_EVENTS", None)
        # The fixture emulates its own terminal, not the parent's terminal app.
        for name in ("WT_SESSION", "WT_PROFILE_ID", "TERM_PROGRAM", "TERM_PROGRAM_VERSION",
                     "COLORTERM", "ANSICON", "ConEmuANSI", "ConEmuPID", "NO_COLOR", "FORCE_COLOR"):
            self.env.pop(name, None)
        for name in ("APPDATA", "LOCALAPPDATA"):
            directory = self.home / name.lower()
            directory.mkdir()
            self.env[name] = str(directory)
        if os.name == "nt":
            # Never allow a test failure to install packages in the real prefix.
            guard = self.home / "guard"
            guard.mkdir()
            (guard / "npm.cmd").write_text('@echo off\necho Unexpected npm install in test 1>&2\nexit /b 97\n')
            self.env["PATH"] = str(guard) + os.pathsep + self.env["PATH"]

    def install(self):
        if os.name == "nt":
            result = subprocess.run([shutil.which("powershell") or shutil.which("pwsh"),
                                     "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                     str(ROOT / "install.ps1"), "-Yes", "-NoPath"],
                                    env=self.env, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=90)
            launcher = [str(self.home / "bin/xingchi-codex-runner.py")]
        else:
            result = subprocess.run(["sh", str(ROOT / "install.sh"), "--yes"], env=self.env,
                                    capture_output=True, text=True, timeout=45)
            launcher = [str(self.home / "bin/xingchi-codex-runner.py")]
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [sys.executable, *launcher]

    def test_installed_launcher_rolls_over_twice_and_reads_original_history_without_input(self):
        launcher = self.install()
        if os.name == "nt":
            from xingchi_conpty import WindowsChild as Child
        else:
            from xingchi_tui import PosixChild as Child
        # A genuine pseudo-console exercises the same terminal wrapper as users.
        child = Child([*launcher, "-m", "gpt-6.1-sol", "--no-alt-screen",
                       "-c", "hooks.PostModelRequest=[]",
                       "Remember AUTOMATIC_ROOT_MARKER_381 and finish the work."],
                      self.env, self.home, os.terminal_size((140, 40)))
        queue = Queue()
        terminal_queries = TerminalQueryReplies()

        def read():
            try:
                while data := child.read():
                    queue.put(data)
            except OSError:
                pass
            finally:
                queue.put(None)

        reader = Thread(target=read, daemon=True)

        def close():
            # Let the wrapper finish its own native-child shutdown before the
            # temporary HOME is removed. Keep draining the console throughout.
            try:
                if child.poll() is None:
                    child.write(b"\x03\x15/quit\r")
                    deadline = monotonic() + 8
                    while child.poll() is None and monotonic() < deadline:
                        try:
                            data = queue.get(timeout=0.05)
                        except Empty:
                            continue
                        if data is None:
                            break
                        for reply in terminal_queries.feed(data):
                            child.write(reply)
            except OSError:
                pass  # The child may finish between poll() and write().
            finally:
                try:
                    child.close()
                finally:
                    if reader.ident is not None:
                        reader.join(timeout=3)

        self.addCleanup(close)
        reader.start()
        output = bytearray()
        # Three native sessions include repeated cold PowerShell/Python hook
        # startups on Windows. Keep the same rollover/history assertions while
        # allowing those real processes to finish on a loaded Windows runner.
        deadline = monotonic() + (120 if os.name == "nt" else 50)
        while monotonic() < deadline:
            try:
                data = queue.get(timeout=0.1)
                if data is None:
                    break
                output.extend(data)
                for reply in terminal_queries.feed(data):
                    child.write(reply)
            except Empty:
                pass
            posts = [r for r in self.server.requests if r["method"] == "POST"]
            if len(self.server.ids) == 3 and len(posts) >= 5 and b"Smoke reply." in output:
                break
            if child.poll() is not None:
                break
        text = output.decode("utf-8", errors="replace")
        self.assertEqual(len(self.server.ids), 3, text[-6000:])
        self.assertEqual(self.server.limit_failures,
                         dict(zip(self.server.ids[:2], SESSION_LIMIT_CODES)))
        # ConPTY may coalesce redraws, so session IDs and returned cap codes
        # prove both handoffs; transient terminal banners cannot be counted.
        self.assertIn("automatically inheriting", text)
        self.assertNotIn("Inherit a saved session", text, "Automatic recovery must not open a picker")
        posts = [r for r in self.server.requests if r["method"] == "POST"]
        final_posts = [r for r in posts if r["headers"].get("session-id") == self.server.ids[2]]
        self.assertGreaterEqual(len(final_posts), 3, text[-6000:])
        # Old turns are fetched on demand, not replayed into the fresh request.
        self.assertNotIn("AUTOMATIC_ROOT_MARKER_381", final_posts[0]["body"].decode())
        self.assertIn("AUTOMATIC_ROOT_MARKER_381", final_posts[2]["body"].decode())
        self.assertIn("Smoke reply.", text)
        self.assertTrue(all(r["headers"].get("authorization") == "Bearer " + KEY for r in posts))


class AutoSmokeFixtureTests(unittest.TestCase):
    def make_fixture(self):
        fixture = AutoSmokeTests(
            "test_installed_launcher_rolls_over_twice_and_reads_original_history_without_input"
        )
        self.addCleanup(fixture.doCleanups)
        with patch(__name__ + ".ThreadingHTTPServer") as server, patch(__name__ + ".Thread"):
            server.return_value.server_port = 12345
            fixture.setUp()
        return fixture

    def test_optional_plugin_sync_is_disabled_in_temporary_config(self):
        fixture = self.make_fixture()
        config = fixture.home / ".codex" / "config.toml"
        settings = tomllib.loads(config.read_text(encoding="utf-8"))
        self.assertIs(settings["features"]["plugins"], False)
        self.assertEqual(Path(fixture.env["CODEX_HOME"]), config.parent)

    def test_appdata_directories_are_created_under_temporary_home(self):
        inherited = {"PATH": os.defpath, "APPDATA": "parent-appdata",
                     "LOCALAPPDATA": "parent-localappdata"}
        with patch.dict(os.environ, inherited, clear=True):
            fixture = self.make_fixture()
            for name in ("APPDATA", "LOCALAPPDATA"):
                with self.subTest(name=name):
                    directory = fixture.home / name.lower()
                    self.assertEqual(fixture.env[name], str(directory))
                    self.assertTrue(directory.is_dir())
                    self.assertEqual(os.environ[name], inherited[name])
            self.assertEqual(fixture.env["TERM"], "xterm-256color")

    def test_terminal_identity_and_color_overrides_are_not_inherited(self):
        names = ("WT_SESSION", "WT_PROFILE_ID", "TERM_PROGRAM", "TERM_PROGRAM_VERSION",
                 "COLORTERM", "ANSICON", "ConEmuANSI", "ConEmuPID", "NO_COLOR", "FORCE_COLOR")
        inherited = {"PATH": os.defpath, "TERM": "parent-terminal",
                     **{name: "parent-value" for name in names}}
        with patch.dict(os.environ, inherited, clear=True):
            fixture = self.make_fixture()
            for name in names:
                with self.subTest(name=name):
                    self.assertNotIn(name, fixture.env)
                    self.assertEqual(os.environ[name], inherited[name])
            self.assertEqual(fixture.env["TERM"], "xterm-256color")
            self.assertEqual(os.environ["TERM"], "parent-terminal")


if __name__ == "__main__":
    unittest.main()
