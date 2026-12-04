"""Exercise the Windows terminal transport on the native Windows CI runner."""

import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
import tempfile
import threading
from time import monotonic
import unittest
from unittest.mock import Mock, call, patch, sentinel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))


class WindowsChildCleanupTests(unittest.TestCase):
    def make_child(self, wait_results):
        from xingchi_conpty import WindowsChild

        child = WindowsChild.__new__(WindowsChild)
        child.dll = Mock()
        child.dll.WaitForSingleObject.side_effect = wait_results
        child.dll.TerminateProcess.return_value = True
        child.process, child.console = sentinel.process, sentinel.console
        child.input_fd, child.output_fd = 41, 42
        child.poll = Mock(return_value=None)
        child.write = Mock()
        return child

    def test_forced_close_waits_for_exit_before_releasing_any_handles(self):
        child = self.make_child([0x102, 0])
        events = Mock()
        events.attach_mock(child.dll, "dll")
        with patch("xingchi_conpty.os.close") as close_fd:
            events.attach_mock(close_fd, "close_fd")
            child.close()
            self.assertEqual(events.mock_calls, [
                call.dll.WaitForSingleObject(sentinel.process, 2000),
                call.dll.TerminateProcess(sentinel.process, 1),
                call.dll.WaitForSingleObject(sentinel.process, 5000),
                call.dll.CloseHandle(sentinel.process),
                call.dll.ClosePseudoConsole(sentinel.console),
                call.close_fd(41), call.close_fd(42),
            ])
            child.close()
            self.assertEqual(close_fd.call_count, 2, "Repeated close must be harmless")
        self.assertIsNone(child.process)
        self.assertIsNone(child.console)
        self.assertIsNone(child.input_fd)
        self.assertIsNone(child.output_fd)

    def test_forced_close_timeout_keeps_handles_available_for_retry(self):
        child = self.make_child([0x102, 0x102])
        with patch("xingchi_conpty.os.close") as close_fd:
            with self.assertRaisesRegex(TimeoutError, "terminate"):
                child.close()
            close_fd.assert_not_called()
        self.assertEqual(child.dll.WaitForSingleObject.call_args_list, [
            call(sentinel.process, 2000), call(sentinel.process, 5000),
        ])
        child.dll.TerminateProcess.assert_called_once_with(sentinel.process, 1)
        child.dll.CloseHandle.assert_not_called()
        child.dll.ClosePseudoConsole.assert_not_called()
        self.assertIs(child.process, sentinel.process)
        self.assertIs(child.console, sentinel.console)
        self.assertEqual((child.input_fd, child.output_fd), (41, 42))


@unittest.skipUnless(os.name == "nt", "ConPTY is provided by Windows")
class ConPtyTests(unittest.TestCase):
    def test_child_receives_input_and_transports_output(self):
        self.check_terminal_transport(raw_command=False)

    def test_raw_command_line_receives_input_and_transports_output(self):
        self.check_terminal_transport(raw_command=True)

    def check_terminal_transport(self, raw_command):
        from xingchi_conpty import WindowsChild

        command = [sys.executable, "-u", "-c",
                   "import sys;"
                   "print('TTY_'+str(all(s.isatty() for s in (sys.stdin,sys.stdout,sys.stderr))),flush=True);"
                   "print('CONPTY_STDERR',file=sys.stderr,flush=True);"
                   "print('CONPTY_READY',flush=True);print('REPLY_'+input(),flush=True)"]
        if raw_command:
            command = subprocess.list2cmdline(command)
        child = WindowsChild(command,
                             dict(os.environ), Path.cwd(), os.terminal_size((100, 35)))
        self.addCleanup(child.close)
        output = Queue()

        def read():
            try:
                while data := child.read():
                    output.put(data)
            except OSError:
                pass
            finally:
                output.put(None)

        threading.Thread(target=read, daemon=True).start()
        content = b""

        def receive(marker):
            nonlocal content
            deadline = monotonic() + 10
            while marker not in content:
                try:
                    data = output.get(timeout=max(0, deadline - monotonic()))
                except Empty:
                    self.fail(f"Timed out waiting for {marker!r}; child exit={child.poll()}; output={content!r}")
                if data is None:
                    self.fail(f"ConPTY closed before {marker!r}; child exit={child.poll()}; output={content!r}")
                content += data

        receive(b"CONPTY_READY")
        self.assertIn(b"TTY_True", content, "The child must receive console streams")
        self.assertIn(b"CONPTY_STDERR", content, "Child stderr must also travel through ConPTY")
        child.resize(os.terminal_size((120, 40)))
        child.write(b"hello\r\n")
        receive(b"REPLY_hello")

    def test_redirected_parent_keeps_child_io_inside_pseudoconsole(self):
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()),
             "ConPtyTests.test_child_receives_input_and_transports_output"],
            input=b"", capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode("utf-8", errors="replace"))
        for stream in (result.stdout, result.stderr):
            self.assertNotIn(b"CONPTY_READY", stream, "Child stdout leaked into its parent's redirected stream")
            self.assertNotIn(b"CONPTY_STDERR", stream, "Child stderr leaked into its parent's redirected stream")

    def test_forced_close_releases_child_working_directory(self):
        from xingchi_conpty import WindowsChild

        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory) / "held-cwd"
            cwd.mkdir()
            child = WindowsChild(
                [sys.executable, "-B", "-u", "-c",
                 "import signal, threading;"
                 "signal.signal(signal.SIGINT, signal.SIG_IGN);"
                 "print('CONPTY_HOLDING_CWD', flush=True);"
                 "threading.Event().wait()"],
                dict(os.environ), cwd, os.terminal_size((100, 35)),
            )
            output = Queue()

            def read():
                try:
                    while data := child.read():
                        output.put(data)
                except OSError:
                    pass
                finally:
                    output.put(None)

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                content = b""
                deadline = monotonic() + 15
                while b"CONPTY_HOLDING_CWD" not in content:
                    try:
                        data = output.get(timeout=max(0, deadline - monotonic()))
                    except Empty:
                        self.fail(f"Child did not become ready: {content!r}")
                    if data is None:
                        self.fail(f"Child exited before holding its cwd: {content!r}")
                    content += data

                process = child.process
                with patch.object(child.dll, "TerminateProcess",
                                  wraps=child.dll.TerminateProcess) as terminate:
                    child.close()
                    terminate.assert_called_once_with(process, 1)
                cwd.rmdir()
                self.assertFalse(cwd.exists(), "close must release the child's working directory")
                reader.join(timeout=3)
                self.assertFalse(reader.is_alive(), "ConPTY output reader did not finish")
            finally:
                child.close()
                reader.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
