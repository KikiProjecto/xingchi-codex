"""Installed Windows .cmd + native ConPTY: typed /inherit stays local.

Automatic rollover tests never type into the composer. In Win32 input mode,
ConPTY delivers '/' to the wrapper as CSI 191;53;47;1;0;1_, not a literal
slash. Exercise that real console path rather than injecting decoded keys.
"""

import json
import os
from queue import Empty, Queue
import re
import shutil
from threading import Thread
from time import monotonic
import unittest

import test_auto_smoke as auto_smoke


@unittest.skipUnless(os.name == "nt", "native ConPTY requires Windows")
@unittest.skipUnless(shutil.which("codex"), "Codex CLI is not installed")
@unittest.skipUnless(shutil.which("powershell") or shutil.which("pwsh"),
                     "the Windows installer requires PowerShell")
class WindowsInheritSmokeTests(unittest.TestCase):
    # Reuse the isolated provider/install fixture without inheriting its test.
    setUp = auto_smoke.AutoSmokeTests.setUp
    install = auto_smoke.AutoSmokeTests.install

    def test_installed_cmd_opens_and_cancels_inherit_without_a_model_request(self):
        from xingchi_conpty import WindowsChild
        from xingchi_tui import TerminalScreen

        for name in ("APPDATA", "LOCALAPPDATA"):
            directory = self.home / name.lower()
            directory.mkdir(exist_ok=True)
            self.env[name] = str(directory)
        self.install()
        launcher = self.home / "bin" / "xingchi-codex.cmd"
        self.assertTrue(launcher.is_file(), "the installer must generate the .cmd launcher")
        with (self.home / ".codex" / "config.toml").open("a", encoding="utf-8") as config:
            config.write('\n[projects.' + json.dumps(str(self.home)) + ']\ntrust_level = "trusted"\n')

        size = os.terminal_size((140, 40))
        child = WindowsChild(
            [self.env.get("COMSPEC", "cmd.exe"), "/d", "/c", str(launcher),
             "-m", "gpt-6.1-sol", "--no-alt-screen"],
            self.env, self.home, size,
        )
        queue = Queue()
        output = bytearray()
        screen = TerminalScreen(size)
        pending_reports = b""
        reports = re.compile(rb"\x1b(?:\[6n|\[c|\[\?u|\[\?1007\$p|\]11;\?(?:\x07|\x1b\\))")
        replies = {
            b"\x1b[6n": b"\x1b[1;1R",
            b"\x1b[c": b"\x1b[?1;2c",
            b"\x1b[?u": b"\x1b[?0u",
            b"\x1b[?1007$p": b"\x1b[?1007;2$y",
        }

        def read():
            try:
                while data := child.read():
                    queue.put(data)
            except OSError:
                pass
            finally:
                queue.put(None)

        reader = Thread(target=read, daemon=True)

        def pump(condition, seconds=12):
            """Drain ConPTY and answer terminal queries, including split ones."""
            nonlocal pending_reports
            deadline = monotonic() + seconds
            while monotonic() < deadline:
                try:
                    data = queue.get(timeout=0.05)
                except Empty:
                    if condition():
                        return True
                    if child.poll() is not None:
                        return False
                    continue
                if data is None:
                    return condition()
                output.extend(data)
                screen.feed(data)
                pending_reports += data
                end = 0
                for match in reports.finditer(pending_reports):
                    child.write(replies.get(match[0], b"\x1b]11;rgb:0000/0000/0000\x1b\\"))
                    end = match.end()
                pending_reports = pending_reports[end:][-32:]
                if condition():
                    return True
            return False

        def diagnostic():
            status = child.poll() if child.process else "closed"
            return (f"child exit={status}\n"
                    + "\n".join(screen.line(row) for row in range(screen.rows))
                    + "\nRecent ConPTY output:\n"
                    + output[-6000:].decode("utf-8", errors="replace"))

        def no_model_request():
            posts = [r["path"] for r in self.server.requests if r["method"] == "POST"]
            if posts:
                self.fail("Typing/opening/cancelling /inherit sent a provider POST: "
                          + repr(posts) + "\n" + diagnostic())

        def wait_for(condition, description, seconds=12):
            ready = pump(condition, seconds)
            no_model_request()
            self.assertTrue(ready, description + "\n" + diagnostic())
            self.assertIsNone(child.poll(), "the interactive launcher exited\n" + diagnostic())

        def composer_ready():
            return screen.ready and screen.empty_composer()

        def inherit_rows():
            return [row for row in range(screen.rows)
                    if screen.line(row).lstrip().startswith("› /inherit ")
                    and "choose a saved session" in screen.line(row)]

        def picker_ready():
            return screen.ready and "Inherit a saved session" in screen.line(0)

        def native_menu_ready():
            return screen.ready and bool(inherit_rows()) and any(
                re.match(r"^\s*/model\s{2,}", screen.line(row)) for row in range(screen.rows))

        def close():
            # Keep the reader draining while the owned console/process exits.
            try:
                if child.poll() is None:
                    child.write(b"\x1b")
                    pump(composer_ready, 3)
                    child.write(b"\x15/quit\r")
                    pump(lambda: child.poll() is not None, 5)
            except OSError:
                pass
            finally:
                try:
                    child.close()
                finally:
                    reader.join(timeout=3)

        self.addCleanup(no_model_request)
        self.addCleanup(close)
        reader.start()
        wait_for(lambda: b"YOLO mode" in output and composer_ready(),
                 "native YOLO-mode composer did not become ready", seconds=40)

        # Literal input crosses the real ConPTY Win32 key-record conversion.
        child.write(b"/")
        wait_for(native_menu_ready, "typing '/' did not display /inherit above the native menu")
        self.assertEqual(len(inherit_rows()), 1, diagnostic())
        self.assertLess(inherit_rows()[0], screen.rows - 1, "a footer hint is not a command row")
        child.write(b"\r")
        wait_for(picker_ready, "Enter on /inherit did not open 'Inherit a saved session'")
        child.write(b"\x1b")
        wait_for(composer_ready, "Esc did not return to the native composer")
        self.assertNotIn("Inherit a saved session", screen.line(0), diagnostic())
        no_model_request()


if __name__ == "__main__":
    unittest.main()
