"""The terminal extension must never send /inherit to a capped model."""

from contextlib import ExitStack, nullcontext
from io import BytesIO
from pathlib import Path
import os
from queue import Queue
import sys
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import xingchi_tui as tui
from xingchi_tui import (ExitIntent, InputKeys, SessionMenu, SlashInput, TerminalRenderer,
                         TerminalScreen, interactive_options, launch_directory)


class InheritTerminalTests(unittest.TestCase):
    def test_inherit_is_intercepted_before_enter_reaches_codex(self):
        composer = SlashInput()
        sent = b""
        for key in b"/inherit":
            data, selected = composer.feed(bytes([key]))
            sent += data
            self.assertIsNone(selected)
        data, selected = composer.feed(b"\r")
        self.assertEqual(selected, "")
        self.assertEqual(sent + data, b"/inherit\x15")
        self.assertNotIn(b"\r", sent + data)

    def test_other_slash_commands_and_terminal_replies_are_preserved(self):
        composer = SlashInput()
        sent = b""
        for key in (b"/", b"i", b"\x1b[1;2R", b"m", b"p", b"o", b"r", b"t", b"\r"):
            data, selected = composer.feed(key)
            sent += data
            self.assertIsNone(selected)
        self.assertEqual(sent, b"/i\x1b[1;2Rmport\r")

    def test_backspace_cancellation_and_inline_session_filter(self):
        composer = SlashInput()
        for key in b"/inhe":
            composer.feed(bytes([key]))
        composer.feed(b"\x7f")
        self.assertEqual(composer.candidate, b"/inh")
        self.assertEqual(composer.feed(b"\x1b"), (b"\x15", None))
        for key in b"/inherit renderer":
            composer.feed(bytes([key]))
        self.assertEqual(composer.feed(b"\r"), (b"\x15", "renderer"))

    def test_slash_popup_selects_inherit_without_typing_its_name(self):
        composer = SlashInput()
        self.assertEqual(composer.feed(b"/"), (b"/", None))
        self.assertEqual(composer.feed(b"\r"), (b"\x15", ""))

    def test_arrows_select_native_commands_and_return_to_inherit(self):
        composer = SlashInput()
        composer.feed(b"/")
        self.assertEqual(composer.feed(b"\x1b[B", native_available=True), (b"", None))
        self.assertFalse(composer.inherit_selected)
        self.assertEqual(composer.feed(b"\r"), (b"\r", None))
        composer.feed(b"/")
        composer.feed(b"\x1b[B", native_available=True)
        self.assertEqual(composer.feed(b"\x1b[A", native_available=True, native_first=True), (b"", None))
        self.assertTrue(composer.inherit_selected)
        self.assertEqual(composer.feed(b"\r"), (b"\x15", ""))

    def test_typed_prefix_is_forwarded_for_native_filtering(self):
        composer = SlashInput()
        sent = b"".join(composer.feed(bytes([key]))[0] for key in b"/inh")
        self.assertEqual(sent, b"/inh")
        self.assertEqual(composer.feed(b"\r"), (b"\x15", ""))

    def test_terminal_startup_reports_do_not_disable_the_command(self):
        composer = SlashInput()
        for report in (b"\x1b[?0u", b"\x1b[?1007;2$y", b"\x1b[?1;2c",
                       b"\x1b]11;rgb:0000/0000/0000\x1b\\", b"\x1bP>|terminal\x1b\\"):
            self.assertEqual(composer.feed(report), (report, None))
        composer.feed(b"/")
        self.assertEqual(composer.feed(b"\r"), (b"\x15", ""))

    def test_closing_a_native_picker_does_not_disable_the_next_command(self):
        composer = SlashInput()
        for key in b"/model\r":
            composer.feed(bytes([key]))
        composer.feed(b"\x1b")
        for key in b"/inherit":
            composer.feed(bytes([key]))
        self.assertEqual(composer.feed(b"\r"), (b"\x15", ""))

    def test_enhanced_keyboard_keys_and_releases_select_inherit(self):
        composer = SlashInput()
        self.assertEqual(composer.feed(b"\x1b[47u"), (b"\x1b[47u", None))
        self.assertEqual(composer.feed(b"\x1b[47;1:3u"), (b"\x1b[47;1:3u", None))
        self.assertEqual(composer.feed(b"\x1b[13u"), (b"\x15", ""))
        menu = SessionMenu()
        menu.sessions = [{"id": "one"}, {"id": "two"}]
        menu.key(b"\x1b[1;1B", 10)
        self.assertEqual(menu.key(b"\x1b[13u", 10), "two")
        self.assertEqual(menu.key(b"\x1b[27u", 10), "cancel")

    def test_win32_key_records_open_inherit_without_forwarding_enter(self):
        composer = SlashInput()
        keys = InputKeys()
        sent = bytearray()
        # Include the mode handshake, modifiers, releases, and split records
        # seen in a real Windows Terminal/ConPTY session.
        records = [b"\x1b[0;0;0;0;0;1_", b"\x1b[16;42;0;1;16;1_"]
        for character in "/inherit":
            virtual = 191 if character == "/" else ord(character.upper())
            records.extend(f"\x1b[{virtual};0;{ord(character)};{down};0;1_".encode()
                           for down in (1, 0))
        raw = b"".join(records)
        for start in range(0, len(raw), 7):
            for key in keys.feed(raw[start:start + 7]):
                data, selected = composer.feed(key)
                sent.extend(data)
                self.assertIsNone(selected)
        self.assertEqual(bytes(sent), raw)
        self.assertEqual(composer.candidate, b"/inherit")
        self.assertEqual(composer.feed(b"\x1b[13;28;13;1;0;1_"), (b"\x15", ""))

    def test_win32_navigation_controls_and_modified_enter(self):
        composer = SlashInput()
        composer.feed(b"\x1b[191;53;47;1;0;1_")
        self.assertEqual(composer.feed(b"\x1b[40;80;0;1;0;1_", native_available=True), (b"", None))
        self.assertFalse(composer.inherit_selected)
        self.assertEqual(composer.feed(b"\x1b[38;72;0;1;0;1_", native_available=True,
                                       native_first=True), (b"", None))
        self.assertEqual(composer.feed(b"\x1b[13;28;13;1;0;1_"), (b"\x15", ""))
        intent = ExitIntent()
        self.assertTrue(intent.feed(b"\x1b[67;46;3;1;8;1_"))
        self.assertFalse(intent.feed(b"\x1b[67;46;3;0;8;1_"))
        for raw in (b"\x1b[13;28;13;1;16;1_", b"\x1b[13;28;13;1;8;1_",
                    b"\x1b[65;30;97;1;2;1_", b"\x1b[65;30;97;1;0;3_"):
            with self.subTest(raw=raw):
                self.assertEqual(tui.logical_key(raw), raw)
        self.assertEqual(tui.logical_key(b"\x1b[85;22;21;1;8;1_"), b"\x15")
        self.assertEqual(tui.logical_key(b"\x1b[0;0;233;1;0;1_"), "é".encode())
        surrogate = b"\x1b[0;0;55357;1;0;1_"
        self.assertEqual(tui.logical_key(surrogate), surrogate)

    def test_win32_modified_controls_do_not_select_or_cancel_inherit(self):
        for raw in (b"\x1b[9;15;9;1;8;1_", b"\x1b[9;15;9;1;24;1_",
                    b"\x1b[67;46;3;1;24;1_"):
            with self.subTest(raw=raw):
                composer = SlashInput()
                composer.feed(b"/")
                self.assertEqual(composer.feed(raw), (raw, None))
                self.assertFalse(ExitIntent().feed(raw))
                menu = SessionMenu()
                menu.sessions = [{"id": "one"}]
                self.assertIsNone(menu.key(raw, 10))

    def test_escape_sequences_and_utf8_survive_split_reads(self):
        keys = InputKeys()
        self.assertEqual(keys.feed(b"\x1b["), [])
        self.assertEqual(keys.feed(b"A\xc3"), [b"\x1b[A"])
        self.assertEqual(keys.feed(b"\xa9"), ["é".encode()])
        self.assertEqual(keys.feed(b"\x1b[200~/inherit"), [])
        self.assertEqual(keys.feed(b"\x1b[201~"), [b"\x1b[200~/inherit\x1b[201~"])
        self.assertEqual(keys.feed(b"\x1b]11;rgb:0000/0000/0000\x1b"), [])
        self.assertEqual(keys.feed(b"\\"), [b"\x1b]11;rgb:0000/0000/0000\x1b\\"])
        self.assertEqual(keys.feed(b"\x1bP>|ter"), [])
        self.assertEqual(keys.feed(b"minal\x1b\\"), [b"\x1bP>|terminal\x1b\\"])

    def test_pasted_command_and_cleared_draft_work(self):
        composer = SlashInput()
        composer.feed(b"x")
        composer.feed(b"\x7f")
        data, selected = composer.feed(b"\x1b[200~/inherit\x1b[201~")
        self.assertEqual(data, b"\x1b[200~/inherit\x1b[201~")
        self.assertEqual(composer.feed(b"\r"), (b"\x15", ""))

    def test_picker_filters_navigates_selects_and_cancels(self):
        menu = SessionMenu()
        menu.sessions = [{"id": "first-id", "name": "Bevy house", "archived": False},
                         {"id": "second-id", "name": "Bevy renderer", "archived": False}]
        menu.key(b"\x1b[B", 10)
        self.assertEqual(menu.key(b"\r", 10), "second-id")
        menu.key(b"h", 10)
        menu.key(b"o", 10)
        self.assertEqual(menu.key(b"\r", 10), "first-id")
        self.assertEqual(menu.key(b"\x1b", 10), "cancel")

    def test_restart_keeps_settings_but_drops_old_resume_and_prompt(self):
        self.assertEqual(interactive_options(["-m", "chosen-model", "resume", "--last", "old prompt",
                                              "-c", "model_reasoning_effort=high"]),
                         ["-m", "chosen-model", "-c", "model_reasoning_effort=high"])
        self.assertIsNone(interactive_options(["-m", "chosen-model", "exec", "do something"]))
        self.assertIsNone(interactive_options(["--help"]))


class ExitIntentTests(unittest.TestCase):
    def feed(self, intent, data):
        return [intent.feed(key) for key in InputKeys().feed(data)]

    def test_only_exact_submitted_exit_commands_cancel(self):
        for command in (b"/quit", b"/exit", b"/quit  "):
            with self.subTest(command=command):
                intent = ExitIntent()
                self.assertFalse(any(self.feed(intent, command)))
                self.assertTrue(intent.feed(b"\r"))
                self.assertTrue(intent.exiting)
        for prompt in (b'Explain "/quit"', b'"/exit"', b" /quit", b"/quit later",
                       b"/exit-code", b"Tell me about /quit and /exit"):
            with self.subTest(prompt=prompt):
                intent = ExitIntent()
                self.assertFalse(any(self.feed(intent, prompt + b"\r")))
                self.assertFalse(intent.exiting)

    def test_pastes_are_one_opaque_draft_until_explicit_submission(self):
        for text in (b'Explain "/quit"', b"example\n/exit", b"/quit\r/exit",
                     b"literal \x03 and \x04", b"/exit\n"):
            with self.subTest(text=text):
                intent = ExitIntent()
                self.assertFalse(intent.feed(b"\x1b[200~" + text + b"\x1b[201~"))
                self.assertFalse(intent.feed(b"\r"))
                self.assertFalse(intent.exiting)
        intent = ExitIntent()
        self.assertFalse(intent.feed(b"\x1b[200~/quit\x1b[201~"))
        self.assertTrue(intent.feed(b"\r"), "Submitting an exact pasted command is explicit intent")

    def test_draft_edits_do_not_leave_a_stale_exit_candidate(self):
        intent = ExitIntent()
        self.feed(intent, b"/quix\x7ft")
        self.assertTrue(intent.feed(b"\r"))
        intent = ExitIntent()
        self.feed(intent, b"/quit\x01say ")
        self.assertFalse(intent.feed(b"\r"))
        intent = ExitIntent()
        self.feed(intent, b"unfinished draft\x15/exit")
        self.assertTrue(intent.feed(b"\r"))
        intent = ExitIntent()
        self.feed(intent, b"/quit extra\x01\x06\x06\x06\x06\x06\x15")
        self.assertFalse(intent.feed(b"\r"), "Ctrl-U retains text after the cursor")

    def test_unknown_composer_edits_do_not_guess_an_exit_command(self):
        for edit in (b"\x1b[A", b"\x1b[B", b"\x1b[3;5~", b"\x17"):
            with self.subTest(edit=edit):
                intent = ExitIntent()
                self.feed(intent, b"/quit")
                self.assertFalse(intent.feed(edit))
                self.assertFalse(intent.feed(b"\r"))
                self.assertFalse(intent.exiting)

    def test_terminal_reports_and_enhanced_key_releases_are_not_edits(self):
        intent = ExitIntent()
        self.feed(intent, b"/exit")
        for report in (b"\x1b[1;2R", b"\x1b[?1;2c", b"\x1b]0;/quit\x07", b"\x1b[116;1:3u"):
            self.assertFalse(intent.feed(report))
        self.assertTrue(intent.feed(b"\x1b[13u"))

    def test_native_command_popup_selection_and_tab_completion(self):
        for key in (b"\r", b"\t"):
            with self.subTest(key=key):
                intent = ExitIntent()
                self.feed(intent, b"/")
                intent.feed(b"\x1b[B", popup=True)
                cancelled = intent.feed(key, popup=True, native_command="/quit")
                if key == b"\t":
                    self.assertFalse(cancelled)
                    cancelled = intent.feed(b"\r")
                self.assertTrue(cancelled)
        intent = ExitIntent()
        self.feed(intent, b'Quote "/quit"')
        self.assertFalse(intent.feed(b"\r", popup=True, native_command="/quit"))

    def test_control_c_and_eot_cancel_without_becoming_sticky_exit_commands(self):
        for key in (b"\x03", b"\x04", b"\x1b[99;5u", b"\x1b[100;5u",
                    b"\x1b[3u", b"\x1b[4u"):
            with self.subTest(key=key):
                intent = ExitIntent()
                self.feed(intent, b"draft")
                self.assertTrue(intent.feed(key))
                self.assertEqual(intent.text, "")
                self.assertFalse(intent.exiting)


class LaunchDirectoryTests(unittest.TestCase):
    def test_cd_is_read_across_subcommands_and_session_selectors(self):
        target = Path.cwd() / "selected project"
        for args in (["resume", "--last", "-C", str(target)],
                     ["resume", "saved-session", "--cd", str(target)],
                     ["fork", "saved-session", "--cd=" + str(target)],
                     ["agents", "-C", str(target)],
                     ["-C" + str(target)], ["-C=" + str(target)]):
            with self.subTest(args=args):
                self.assertEqual(launch_directory(args), target.resolve())

    def test_option_values_and_positional_prompts_remain_opaque(self):
        cwd = Path.cwd().resolve()
        target = cwd / "selected"
        decoy = "--cd=" + str(cwd / "decoy")
        for option in tui.VALUE_OPTIONS - {"-C", "--cd"}:
            with self.subTest(option=option):
                self.assertEqual(launch_directory([option, decoy]), cwd)
                self.assertEqual(launch_directory([option, "resume", "fork", "--last", "-C", str(target)]),
                                 target.resolve())
        for args in (["Explain -C decoy and --cd=decoy"],
                     ["resume", "saved-session", 'Discuss "--cd=decoy"'],
                     ["--", "resume", "-C", str(target)],
                     ["fork", "saved-session", "--", "--cd=" + str(target)],
                     ["-C"], ["-C", "--"]):
            with self.subTest(args=args):
                self.assertEqual(launch_directory(args), cwd)

    def test_directory_flags_after_an_opaque_prompt_and_home_expansion(self):
        target = Path.cwd() / "selected"
        self.assertEqual(launch_directory(["resume", "saved-session", "opaque prompt", "-C", str(target)]),
                         target.resolve())
        with patch.dict(os.environ, {"HOME": str(Path.cwd()), "USERPROFILE": str(Path.cwd())}):
            self.assertEqual(launch_directory(["fork", "--last", "--cd=~/selected"]), target.resolve())


class RecoveryExitTests(unittest.TestCase):
    def run_pending_recovery(self, chunks, *, stale_pending=False):
        """No processes, installers or real terminal state are used by this relay."""
        clock, children = [0.0], []
        script = [("idle", None, None), *[("input", None, chunk) for chunk in chunks],
                  ("exit", 1, None)]
        session = "10000000-0000-0000-0000-000000000001"

        class Auto:
            id = session
            model = "test-model"
            pending = None
            cancel_calls = 0
            cancelled = False
            cancelled_at = -1

            def new_child(self, source=None):
                self.pending = session if source is None else None
                self.cancelled = False
                self.cancelled_at = -1
                return "unused-test-event-directory"

            def cancel(self):
                self.cancel_calls += 1
                self.pending = None
                self.cancelled = True
                self.cancelled_at += 1

            def poll(self):
                if self.pending and clock[0] >= 3:
                    selected, self.pending = self.pending, None
                    return selected

            def can_handoff(self, selected):
                return selected == self.id and not self.cancelled

        auto = Auto()

        class Events:
            def put(self, event):
                script.append(event)

            def get(self, timeout):
                clock[0] += 0.25
                if clock[0] > 5:
                    raise AssertionError("Terminal relay did not honor exit or finish recovery")
                event = script.pop(0) if script else ("idle", None, None)
                if event[0] == "exit":
                    children[0].code = 0
                    if stale_pending and auto.cancel_calls:
                        auto.pending = session
                return event

        class NoThread:
            def __init__(self, target, args=(), **kwargs):
                self.target, self.args = target, args

            def start(self):
                if self.target.__name__ == "prepare":
                    self.target(*self.args)

        class Child:
            def __init__(self, command, env, cwd, size):
                self.code = 0 if children else None
                self.sent = bytearray()
                children.append(self)

            def write(self, data):
                self.sent.extend(data)

            def poll(self):
                return self.code

            def resize(self, size):
                pass

            def close(self):
                self.code = 0

        fresh = Mock(return_value=["fake-fresh-command"])
        console = SimpleNamespace(WindowsChild=Child, raw_console=lambda: nullcontext())
        output = SimpleNamespace(buffer=BytesIO())
        with ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, {"xingchi_conpty": console}))
            stack.enter_context(patch.object(tui, "PosixChild", Child))
            stack.enter_context(patch.object(tui, "Queue", Events))
            stack.enter_context(patch.object(tui, "Thread", NoThread))
            stack.enter_context(patch.object(tui, "monotonic", lambda: clock[0]))
            stack.enter_context(patch.object(tui.shutil, "get_terminal_size", return_value=os.terminal_size((80, 24))))
            stack.enter_context(patch.object(tui.sys, "stdout", output))
            if os.name != "nt":
                stack.enter_context(patch("termios.tcgetattr", return_value=[]))
                stack.enter_context(patch("termios.tcsetattr"))
                stack.enter_context(patch("tty.setraw"))
                stack.enter_context(patch.object(tui.signal, "signal"))
                stack.enter_context(patch.object(tui.sys, "stdin", SimpleNamespace(fileno=lambda: 0)))
            result = tui.run_tui(["fake-initial-command"], {}, Path.cwd(), None, fresh, auto=auto)
        return result, auto, children, fresh

    def test_explicit_exit_never_relaunches_even_if_pending_is_rearmed(self):
        for chunks in ([b"/quit\r"], [b"/ex", b"it", b"\r"],
                       [b"\x1b[200~/quit\x1b[201~", b"\r"]):
            with self.subTest(chunks=chunks):
                result, auto, children, fresh = self.run_pending_recovery(chunks, stale_pending=True)
                self.assertEqual(result, 0)
                self.assertEqual(auto.cancel_calls, 1)
                self.assertEqual(len(children), 1)
                fresh.assert_not_called()
                self.assertEqual(bytes(children[0].sent), b"".join(chunks))

    def test_control_c_eot_and_enhanced_keys_cancel_pending_recovery(self):
        for key in (b"\x03", b"\x04", b"\x1b[99;5u", b"\x1b[100;5u", b"\x1b[3u", b"\x1b[4u"):
            with self.subTest(key=key):
                _, auto, children, fresh = self.run_pending_recovery([key])
                self.assertEqual(auto.cancel_calls, 1)
                self.assertEqual(len(children), 1)
                fresh.assert_not_called()

    def test_quoted_commands_and_pasted_examples_do_not_cancel_recovery(self):
        for chunks in ([b'Explain "/quit" and /exit\r'],
                       [b"\x1b[200~Example:\n/quit\n/exit\x1b[201~", b"\r"],
                       [b"\x1b[200~literal \x03 and \x04\x1b[201~", b"\r"]):
            with self.subTest(chunks=chunks):
                _, auto, children, fresh = self.run_pending_recovery(chunks)
                self.assertEqual(auto.cancel_calls, 0)
                self.assertEqual(len(children), 2)
                fresh.assert_called_once()


class AutomaticPreparationTests(unittest.TestCase):
    def run_preparation(self, scenario, *, error=None):
        """Block a real preparation worker while scripting only the UI events."""
        session = "10000000-0000-0000-0000-000000000001"
        other = "20000000-0000-0000-0000-000000000002"
        clock, children, workers = [0.0], [], []
        started, release, results = Event(), Event(), Queue()

        class Auto:
            id = session
            model = "test-model"
            pending = None
            cancelled = False
            cancelled_at = -1
            resume = False
            retry = Mock()

            def new_child(self, source=None):
                self.id = other if source else session
                self.pending = None if source else session
                self.cancelled, self.cancelled_at = False, -1
                return "unused-test-event-directory"

            def poll(self):
                if self.resume:
                    self.cancelled, self.resume = False, False
                if self.pending and not self.cancelled:
                    selected, self.pending = self.pending, None
                    return selected

            def can_handoff(self, selected):
                return selected == self.id and not self.cancelled

            def cancel(self):
                self.cancelled = True
                self.cancelled_at += 1
                self.pending = None

        class Child:
            def __init__(self, command, env, cwd, size):
                self.command, self.code = command, None
                self.sent, self.close_calls = bytearray(), 0
                children.append(self)

            def write(self, data):
                self.sent.extend(data)

            def resize(self, size):
                pass

            def poll(self):
                return self.code

            def close(self):
                self.close_calls += 1
                self.code = 0

        class Threads:
            def __init__(self, target, args=(), **kwargs):
                self.target, self.args = target, args

            def start(self):
                if self.target.__name__ == "prepare":
                    worker = Thread(target=self.target, args=self.args, daemon=True)
                    workers.append(worker)
                    worker.start()
                elif self.target.__name__ == "load_sessions":
                    self.target(*self.args)

        def prepare(selected, cwd, model=None):
            if model is None:
                return ["manual-command"]
            started.set()
            if not release.wait(timeout=5):
                raise RuntimeError("test did not release preparation")
            if error is not None:
                raise error
            return ["automatic-command"]

        auto, fresh = Auto(), Mock(side_effect=prepare)
        output = SimpleNamespace(buffer=BytesIO())
        state = SimpleNamespace(session=session, other=other, auto=auto, children=children,
                                started=started, release=release, results=results,
                                fresh=fresh, output=output)
        script = iter(scenario(state))

        class Events:
            def put(self, event):
                results.put(event)

            def get(self, timeout):
                clock[0] += 0.25
                try:
                    return next(script)
                except StopIteration:
                    raise AssertionError("Relay exited the scripted scenario without EOF") from None

        console = SimpleNamespace(WindowsChild=Child, raw_console=lambda: nullcontext())
        try:
            with ExitStack() as stack:
                stack.enter_context(patch.dict(sys.modules, {"xingchi_conpty": console}))
                stack.enter_context(patch.object(tui, "PosixChild", Child))
                stack.enter_context(patch.object(tui, "Thread", Threads))
                stack.enter_context(patch.object(tui, "Queue", Events))
                stack.enter_context(patch.object(tui, "monotonic", lambda: clock[0]))
                stack.enter_context(patch.object(tui.shutil, "get_terminal_size",
                                                return_value=os.terminal_size((80, 24))))
                stack.enter_context(patch.object(tui.sys, "stdout", output))
                stack.enter_context(patch.object(tui, "list_threads", return_value=[
                    {"id": other, "name": "Manual choice", "archived": False}]))
                if os.name != "nt":
                    stack.enter_context(patch("termios.tcgetattr", return_value=[]))
                    stack.enter_context(patch("termios.tcsetattr"))
                    stack.enter_context(patch("tty.setraw"))
                    stack.enter_context(patch.object(tui.signal, "signal"))
                    stack.enter_context(patch.object(tui.sys, "stdin", SimpleNamespace(fileno=lambda: 0)))
                result = tui.run_tui(["initial-command"], {}, Path.cwd(), lambda: nullcontext(None),
                                     fresh, auto=auto)
                self.assertEqual(result, 0)
        finally:
            release.set()
            for worker in workers:
                worker.join(timeout=5)
        self.assertTrue(all(not worker.is_alive() for worker in workers))

    def test_cancellation_during_blocked_preparation_never_relaunches_after_new_prompt(self):
        for key in (b"\x03", b"\x04", b"\x1b[99;5u", b"/quit\r", b"/exit\r"):
            for error in (None, RuntimeError("history busy")):
                with self.subTest(key=key, error=error):
                    def scenario(state):
                        yield "idle", None, None
                        self.assertTrue(state.started.wait(timeout=5))
                        yield "input", None, key
                        self.assertTrue(state.auto.cancelled)
                        state.auto.resume = True
                        yield "input", None, b"new prompt\r"
                        state.release.set()
                        yield state.results.get(timeout=5)
                        self.assertEqual(len(state.children), 1)
                        self.assertEqual(state.children[0].close_calls, 0)
                        state.auto.retry.assert_not_called()
                        yield "eof", None, None
                    self.run_preparation(scenario, error=error)

    def test_successful_async_handoff_keeps_input_live_during_preparation(self):
        def scenario(state):
            yield "idle", None, None
            self.assertTrue(state.started.wait(timeout=5))
            yield "input", None, b"still responsive"
            self.assertEqual(bytes(state.children[0].sent), b"still responsive")
            self.assertEqual(state.children[0].close_calls, 0)
            state.release.set()
            yield state.results.get(timeout=5)
            self.assertEqual(len(state.children), 2)
            self.assertEqual(state.children[0].close_calls, 1)
            self.assertEqual(state.children[1].command, ["automatic-command"])
            state.fresh.assert_called_once_with(state.session, Path.cwd(), model="test-model")
            yield "eof", None, None
        self.run_preparation(scenario)

    def test_exited_child_waits_for_pending_preparation(self):
        def scenario(state):
            yield "idle", None, None
            self.assertTrue(state.started.wait(timeout=5))
            state.children[0].code = 1
            yield "exit", 1, None
            for _ in range(6):
                yield "idle", None, None
            state.release.set()
            yield state.results.get(timeout=5)
            self.assertEqual(len(state.children), 2)
            yield "eof", None, None
        self.run_preparation(scenario)

    def test_foreground_session_change_invalidates_prepared_handoff(self):
        def scenario(state):
            yield "idle", None, None
            self.assertTrue(state.started.wait(timeout=5))
            state.auto.id = state.other
            state.release.set()
            yield state.results.get(timeout=5)
            self.assertEqual(len(state.children), 1)
            self.assertEqual(state.children[0].close_calls, 0)
            state.auto.retry.assert_not_called()
            yield "eof", None, None
        self.run_preparation(scenario)

    def test_newer_success_in_same_session_invalidates_prepared_handoff(self):
        for invalidate_while_blocked in (False, True):
            with self.subTest(invalidate_while_blocked=invalidate_while_blocked):
                def scenario(state):
                    yield "idle", None, None
                    self.assertTrue(state.started.wait(timeout=5))
                    # A newer successful request revokes eligibility through
                    # the public contract, without changing session or cancel state.
                    state.auto.can_handoff = Mock(return_value=False)
                    if invalidate_while_blocked:
                        yield "idle", None, None
                        state.auto.can_handoff.assert_called_with(state.session)
                        # Later eligibility cannot revive the discarded token.
                        state.auto.can_handoff.return_value = True
                    state.release.set()
                    yield state.results.get(timeout=5)
                    self.assertEqual(state.auto.id, state.session)
                    self.assertFalse(state.auto.cancelled)
                    self.assertEqual(len(state.children), 1)
                    self.assertEqual(state.children[0].close_calls, 0)
                    state.auto.retry.assert_not_called()
                    yield "eof", None, None
                self.run_preparation(scenario)

    def test_manual_session_switch_discards_old_automatic_result(self):
        def scenario(state):
            yield "idle", None, None
            self.assertTrue(state.started.wait(timeout=5))
            yield "input", None, b"/inherit\r"
            yield state.results.get(timeout=5)  # Saved-session picker results.
            yield "input", None, b"\r"
            self.assertEqual(len(state.children), 2)
            self.assertEqual(state.children[1].command, ["manual-command"])
            state.release.set()
            yield state.results.get(timeout=5)
            self.assertEqual(len(state.children), 2)
            self.assertEqual(state.children[1].close_calls, 0)
            state.fresh.assert_any_call(state.other, Path.cwd())
            yield "eof", None, None
        self.run_preparation(scenario)

    def test_preparation_error_preserves_child_and_uses_existing_retry_guard(self):
        for retry_error in (None, RuntimeError("three-attempt retry guard")):
            with self.subTest(retry_error=retry_error):
                def scenario(state):
                    yield "idle", None, None
                    self.assertTrue(state.started.wait(timeout=5))
                    state.auto.retry.side_effect = retry_error
                    state.release.set()
                    yield state.results.get(timeout=5)
                    self.assertEqual(len(state.children), 1)
                    self.assertEqual(state.children[0].close_calls, 0)
                    state.auto.retry.assert_called_once_with(state.session)
                    message = str(retry_error) if retry_error else "history busy"
                    self.assertIn(message.encode(), state.output.buffer.getvalue())
                    yield "eof", None, None
                self.run_preparation(scenario, error=RuntimeError("history busy"))


class CommandPopupScreenTests(unittest.TestCase):
    def test_inherit_is_a_selected_row_above_the_native_commands(self):
        native = TerminalScreen(os.terminal_size((80, 24)))
        native.feed(b"\x1b[H\x1b[J\x1b[8;1H\x1b[7m\xe2\x80\xba /model         choose a model\x1b[0m"
                    b"\x1b[9;1H  /presets       run a preset\x1b[18;1H\xe2\x80\xba /\x1b[18;4H")
        rendered = TerminalScreen(os.terminal_size((80, 24)))
        rendered.feed(b"\x1b[8;1H\xe2\x80\xba /model         choose a model"
                      b"\x1b[9;1H  /presets       run a preset\x1b[18;1H\xe2\x80\xba /")
        rendered.feed(native.paint(native.extension_rows(True)).encode())
        self.assertTrue(rendered.line(6).startswith("› /inherit "))
        self.assertTrue(rendered.line(7).startswith("  /model "))
        self.assertEqual(rendered.line(17), "› /")
        self.assertNotIn("/inherit", rendered.line(23), "A footer hint is not a command entry")
        self.assertEqual((rendered.x, rendered.y), (native.x, native.y))

    def test_filtered_inherit_row_stays_next_to_the_composer(self):
        screen = TerminalScreen(os.terminal_size((80, 24)))
        screen.feed("\x1b[6;1H› /inherit\x1b[6;11H".encode())
        changes = screen.extension_rows(True)
        screen.feed(screen.paint(changes).encode())
        self.assertTrue(screen.line(3).startswith("› /inherit "))
        self.assertEqual(screen.line(5), "› /inherit")

    def test_split_escape_sequences_and_synchronized_frames_delay_overlay(self):
        screen = TerminalScreen(os.terminal_size((80, 24)))
        screen.feed(b"\x1b[?2026h\x1b[8;")
        self.assertFalse(screen.ready)
        screen.feed(b"1H\xe2\x80")
        self.assertFalse(screen.ready)
        screen.feed(b"\xba /model         choose\x1b[?2026l\x1b]0;title")
        self.assertFalse(screen.ready)
        screen.feed(b"\x07\x1b[18;4H")
        self.assertTrue(screen.ready)
        self.assertEqual(screen.popup(), ([7], 7))

    def test_scrollback_and_terminal_resize_keep_popup_position(self):
        screen = TerminalScreen(os.terminal_size((80, 24)))
        screen.feed("\x1b[8;1H› /model         choose\x1b[18;1H› /\x1b[1;6r\x1b[1;1H\x1bM\x1b[r\x1b[18;4H".encode())
        self.assertEqual(screen.popup(), ([7], 7))
        screen.resize(os.terminal_size((120, 40)))
        self.assertEqual(screen.popup(), ([7], 7))


class TerminalRedrawTests(unittest.TestCase):
    native_popup = ("\x1b[?2026h\x1b[H\x1b[J\x1b[8;1H› /model         choose a model"
                    "\x1b[9;1H  /presets       run a preset\x1b[18;1H› /\x1b[18;4H\x1b[?2026l").encode()

    def setUp(self):
        self.composer = SlashInput()
        self.composer.feed(b"/")
        size = os.terminal_size((80, 24))
        self.renderer = TerminalRenderer(size)
        self.visible = TerminalScreen(size)
        self.visible.feed(self.renderer.feed(self.native_popup, self.composer))

    def assert_committed_with_inherit(self, output):
        self.assertEqual(output.count(b"\x1b[?2026h"), 1)
        self.assertEqual(output.count(b"\x1b[?2026l"), 1,
                         "Intermediate commits expose the native popup without /inherit")
        self.visible.feed(output)
        self.assertTrue(self.visible.line(6).startswith("› /inherit "))
        self.assertTrue(self.visible.line(7).startswith("  /model "))

    def test_native_repaint_and_extension_are_one_visible_frame(self):
        update = b"\x1b[?2026h\x1b[18;4H\x1b[?2026l\x1b[?2026h\x1b[18;4H\x1b[?2026l"
        self.assert_committed_with_inherit(self.renderer.feed(update, self.composer))

    def test_split_frames_do_not_flush_missing_or_partial_entries(self):
        self.assertEqual(self.renderer.feed(b"\x1b[?2026h\x1b[18;", self.composer), b"")
        self.assertEqual(self.renderer.redraw(self.composer), b"")
        self.assertEqual(self.renderer.feed(b"4H", self.composer), b"")
        self.assertTrue(self.visible.line(6).startswith("› /inherit "))
        self.assert_committed_with_inherit(self.renderer.feed(b"\x1b[?2026l", self.composer))

    def test_unchanged_input_does_not_redraw_the_previous_popup(self):
        self.assertEqual(self.renderer.redraw(self.composer), b"")
        self.composer.feed(b"i")
        self.assertEqual(self.renderer.redraw(self.composer), b"")

    def test_native_relative_cursor_moves_start_from_the_old_native_cursor(self):
        update = b"\x1b[?2026h\x1b[1CXYZ\x1b[?2026l"
        self.assert_committed_with_inherit(self.renderer.feed(update, self.composer))
        self.assertEqual(self.visible.line(17), "› / XYZ")
        self.assertEqual((self.visible.x, self.visible.y),
                         (self.renderer.screen.x, self.renderer.screen.y))

    def test_covering_the_chat_drops_old_overlay_restoration(self):
        self.assertEqual(self.renderer.feed(b"\x1b[?2026h\x1b[H\x1b[J\x1b[?2026l",
                                            self.composer, visible=False), b"")
        self.assertEqual(self.renderer.restore, b"")

    def test_terminal_queries_and_osc_replies_remain_intact(self):
        queries = b"\x1b[6n\x1b]11;?\x1b\\"
        output = self.renderer.feed(queries, self.composer)
        self.assertIn(queries, output)
        self.assert_committed_with_inherit(output)

    def test_shrinking_waits_for_native_repaint_before_touching_the_moved_overlay(self):
        # Terminals can keep the top, scroll to the cursor, or clip the top
        # when shrinking. A pre-repaint cursor query must not add a second row
        # at the old absolute coordinates in any of those layouts.
        for shifted_rows in (0, 7, 10):
            with self.subTest(shifted_rows=shifted_rows):
                composer = SlashInput()
                composer.feed(b"/")
                size = os.terminal_size((120, 40))
                renderer = TerminalRenderer(size)
                visible = TerminalScreen(size)
                native = ("\x1b[?2026h\x1b[H\x1b[J\x1b[28;1H› /model         choose a model"
                          "\x1b[37;1H› /\x1b[37;4H\x1b[?2026l").encode()
                visible.feed(renderer.feed(native, composer))
                self.assertTrue(visible.line(26).startswith("› /inherit "))

                size = os.terminal_size((100, 30))
                visible.cells = visible.cells[shifted_rows:]
                visible.resize(size)
                renderer.resize(size)
                for update in (b"\x1b[6n", b"\x1b]0;title\x07",
                               b"\x1b[?2026h\x1b[?25h\x1b[?2026l"):
                    output = renderer.feed(update, composer)
                    self.assertIn(TerminalRenderer.sync_mode.sub(b"", update), output)
                    visible.feed(output)
                    self.assertEqual([y for y in range(visible.rows)
                                      if visible.line(y).startswith("› /inherit ")],
                                     [26 - shifted_rows])
                composer.inherit_selected = False
                self.assertEqual(renderer.redraw(composer), b"")
                composer.inherit_selected = True

                self.assertEqual(renderer.feed(b"\x1b[?2026h\x1b[H\x1b[", composer), b"")
                self.assertEqual(renderer.feed(b"J\x1b[18;1H", composer), b"")
                self.assertEqual(renderer.redraw(composer), b"")
                output = renderer.feed(("› /model         choose a model"
                                        "\x1b[27;1H› /\x1b[27;4H\x1b[?2026l").encode(), composer)
                self.assertEqual(output.count(b"\x1b[?2026l"), 1)
                visible.feed(output)
                self.assertEqual([y for y in range(visible.rows)
                                  if visible.line(y).startswith("› /inherit ")], [16])
                self.assertTrue(visible.line(17).startswith("  /model "))
                self.assertEqual((visible.x, visible.y), (3, 26))

    def test_unchanged_terminal_size_does_not_suspend_the_extension(self):
        self.renderer.resize(os.terminal_size((80, 24)))
        self.assert_committed_with_inherit(self.renderer.feed(b"\x1b[6n", self.composer))
        self.composer.inherit_selected = False
        self.assertIn(b"  /inherit ", self.renderer.redraw(self.composer))

    def test_inline_resize_resumes_after_clearing_its_viewport_below_history(self):
        size = os.terminal_size((100, 30))
        self.visible.resize(size)
        self.renderer.resize(size)
        update = ("\x1b[?2026h\x1b[6;1H\x1b[J\x1b[8;1H› /model         choose a model"
                  "\x1b[9;1H  /presets       run a preset\x1b[18;1H› /\x1b[18;4H\x1b[?2026l").encode()
        self.assert_committed_with_inherit(self.renderer.feed(update, self.composer))
        self.composer.inherit_selected = False
        self.assertIn(b"  /inherit ", self.renderer.redraw(self.composer))
