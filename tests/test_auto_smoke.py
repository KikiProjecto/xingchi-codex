"""Real Codex + local fake provider: automatic rollover without typed /inherit."""

import importlib.util
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic
import unittest

from test_smoke import _Handler, KEY
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
SESSION_LIMIT_CODES = ("session_turn_limit_exceeded", "session_request_limit_exceeded")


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
        self.addCleanup(child.close)
        queue = Queue()

        def read():
            try:
                while data := child.read():
                    queue.put(data)
            except OSError:
                pass
        Thread(target=read, daemon=True).start()
        output = bytearray()
        deadline = monotonic() + 50
        while monotonic() < deadline:
            try:
                data = queue.get(timeout=0.1)
                output.extend(data)
                if b"\x1b[6n" in data:
                    child.write(b"\x1b[1;1R")
                if b"\x1b[c" in data:
                    child.write(b"\x1b[?1;2c")
                if b"\x1b]11;?" in data:
                    child.write(b"\x1b]11;rgb:0000/0000/0000\x1b\\")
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
        child.write(b"/quit\r")


if __name__ == "__main__":
    unittest.main()
