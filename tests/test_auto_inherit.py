"""Automatic rollover uses lifecycle errors, not rendered model/tool text."""

from contextlib import contextmanager
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter_ns
import tomllib
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from xingchi_auto import AutoInherit, automatic_inheritance, hook_options, record_event
from xingchi_history import history_sources, remember_parent, serve_history

FIRST = "10000000-0000-0000-0000-000000000001"
SECOND = "20000000-0000-0000-0000-000000000002"
THIRD = "30000000-0000-0000-0000-000000000003"


class AutoInheritTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.environment = patch.dict(os.environ, {"XINGCHI_HOME": str(self.home / ".xingchi")})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.auto = AutoInherit(self.home, self.home)
        self.auto.new_child()

    def event(self, name="PostModelRequest", id_=FIRST, timestamp=None, **extra):
        record = {"session_id": id_, "cwd": str(self.home), "model": "chosen-model",
                  "hook_event_name": name, **extra}
        previous = set(self.auto.directory.glob("*.json"))
        with patch.dict(os.environ, {"XINGCHI_INHERIT_EVENTS": str(self.auto.directory)}), \
                patch("sys.stdin", StringIO(json.dumps(record))), \
                patch("xingchi_auto.perf_counter_ns", return_value=(
                    perf_counter_ns() if timestamp is None else timestamp)):
            record_event()
        return next(iter(set(self.auto.directory.glob("*.json")) - previous), None)

    def failed(self, id_=FIRST, turn="turn-1", timestamp=None):
        return self.event(id_=id_, status="failed", turn_id=turn, timestamp=timestamp,
                          error="HTTP 400: session_request_limit_exceeded")

    def tied_files(self, *paths):
        # Reverse filename order and erase filesystem timestamp ordering.
        for index, path in enumerate(paths):
            target = self.auto.directory / f"{len(paths) - index:03}.json"
            path.rename(target)
            os.utime(target, ns=(1_000_000_000, 1_000_000_000))

    def test_cap_selects_exact_session_and_waits_for_history_to_flush(self):
        self.event("SessionStart")
        self.failed()
        self.assertIsNone(self.auto.poll(now=10))
        self.assertEqual(self.auto.poll(now=11), FIRST)
        self.assertEqual(self.auto.model, "chosen-model")
        self.failed()
        self.assertIsNone(self.auto.poll(now=20), "one failed turn must not trigger twice")

    def test_completions_interrupts_account_limits_and_subagents_never_restart(self):
        self.event("SessionStart")
        self.auto.poll(now=0)
        for error in ("insufficient_quota", "rate_limit_exceeded", "401 Unauthorized",
                      "connection reset", "normal assistant completion"):
            self.event(status="failed", error=error)
            self.assertIsNone(self.auto.poll(now=1))
        self.event(status="completed", error="session_turn_limit_exceeded")
        self.event(status="failed", error="session_turn_limit_exceeded", agent_id="child")
        self.assertIsNone(self.auto.poll(now=2))
        self.failed()
        self.auto.poll(now=3)
        self.event("Interrupt")
        self.assertIsNone(self.auto.poll(now=10))
        self.failed(turn="turn-2")
        self.auto.poll(now=11)
        self.event(status="cancelled")
        self.assertIsNone(self.auto.poll(now=20))

    def test_other_session_and_directory_cannot_take_over_foreground(self):
        self.event("SessionStart")
        self.auto.poll(now=0)
        self.failed(id_=SECOND)
        self.event(status="failed", error="session_turn_limit_exceeded", cwd=str(self.home / "other"))
        self.assertIsNone(self.auto.poll(now=10))

    def test_new_foreground_session_replaces_old_pending_cap(self):
        self.event("SessionStart", timestamp=100, source="startup")
        self.failed(timestamp=200)
        self.auto.poll(now=0)
        self.event("SessionStart", id_=SECOND, timestamp=300, source="clear")
        self.failed(id_=SECOND, timestamp=400)
        self.assertIsNone(self.auto.poll(now=1))
        self.assertEqual(self.auto.poll(now=2), SECOND)
        self.assertEqual(self.auto.id, SECOND)

    def test_prepared_handoff_is_invalid_after_a_newer_success(self):
        self.event("SessionStart", timestamp=100)
        self.failed(timestamp=200)
        self.auto.poll(now=0)
        self.assertEqual(self.auto.poll(now=1), FIRST)
        self.assertTrue(self.auto.can_handoff(FIRST))
        self.event(status="completed", timestamp=300)
        self.auto.poll(now=2)
        self.assertFalse(self.auto.can_handoff(FIRST))

    def test_cancelled_preparation_does_not_spend_a_fresh_session_retry(self):
        self.event("SessionStart", timestamp=100)
        self.failed(timestamp=200)
        self.auto.poll(now=0)
        self.assertEqual(self.auto.poll(now=1), FIRST)
        self.assertEqual(self.auto.failures, 1)
        self.auto.cancel(timestamp_ns=300)
        self.assertEqual(self.auto.failures, 0)
        self.assertFalse(self.auto.can_handoff(FIRST))

    def test_only_one_handoff_can_be_preparing_at_a_time(self):
        self.event("SessionStart", timestamp=100)
        self.failed(timestamp=200)
        self.auto.poll(now=0)
        self.assertEqual(self.auto.poll(now=1), FIRST)
        self.failed(turn="new-cap", timestamp=300)
        self.assertIsNone(self.auto.poll(now=2))
        self.assertIsNone(self.auto.poll(now=20))
        self.assertEqual(self.auto.failures, 1)

    def test_newer_unrelated_failure_does_not_reuse_an_old_cap(self):
        self.event("SessionStart", timestamp=100)
        self.failed(timestamp=200)
        self.auto.poll(now=0)
        self.event(status="failed", error="insufficient_quota", timestamp=300)
        self.assertIsNone(self.auto.poll(now=1))
        self.assertIsNone(self.auto.pending)
        self.assertFalse(self.auto.can_handoff(FIRST))

    def test_new_session_cap_waits_for_late_foreground_registration(self):
        self.event("SessionStart", timestamp=100, source="startup")
        self.auto.poll(now=0)
        self.failed(id_=SECOND, timestamp=200)
        self.assertIsNone(self.auto.poll(now=1))
        self.event("SessionStart", id_=SECOND, timestamp=300, source="clear")
        self.assertIsNone(self.auto.poll(now=2))
        self.assertEqual(self.auto.poll(now=3), SECOND)

    def test_retired_startup_cannot_steal_focus_but_explicit_resume_can(self):
        self.event("SessionStart", timestamp=100, source="startup")
        self.event("SessionStart", id_=SECOND, timestamp=200, source="clear")
        self.failed(id_=SECOND, timestamp=300)
        self.auto.poll(now=0)
        # Even a late-starting old startup hook must not revive a retired ID.
        self.event("SessionStart", timestamp=400, source="startup")
        self.assertEqual(self.auto.poll(now=1), SECOND)
        self.event("SessionStart", timestamp=500, source="resume")
        self.failed(timestamp=600)
        self.assertIsNone(self.auto.poll(now=2))
        self.assertEqual(self.auto.poll(now=3), FIRST)

    def test_late_old_clear_registration_does_not_replace_newer_foreground(self):
        self.event("SessionStart", timestamp=100, source="startup")
        self.event("SessionStart", id_=THIRD, timestamp=300, source="clear")
        self.auto.poll(now=0)
        self.event("SessionStart", id_=SECOND, timestamp=200, source="clear")
        self.failed(id_=THIRD, timestamp=400)
        self.assertIsNone(self.auto.poll(now=1))
        self.assertEqual(self.auto.poll(now=2), THIRD)

    def test_hook_arrays_preserve_inline_cli_handlers(self):
        codex_home = self.home / "codex"
        codex_home.mkdir()
        setting = 'hooks.PostModelRequest=[{hooks=[{type="command",command="user-hook"}]}]'
        for args in (["-c", setting], ["--config", setting], ["--config=" + setting],
                     ["-c" + setting], ["-c", 'hooks={PostModelRequest=[{hooks=[{type="command",command="user-hook"}]}]}']):
            with self.subTest(args=args):
                options = hook_options(ROOT / "bin/xingchi-codex-runner.py", args, codex_home)
                values = [tomllib.loads(options[index + 1])["hooks"]["PostModelRequest"]
                          for index, arg in enumerate(options[:-1])
                          if arg == "-c" and options[index + 1].startswith("hooks.PostModelRequest=")]
                self.assertEqual(values[0][0]["hooks"][0]["command"], "user-hook")
                self.assertIn("--inherit-event", values[0][1]["hooks"][0]["command"])

    def test_repeated_rollovers_keep_entire_ancestry(self):
        for id_, parent in ((FIRST, None), (SECOND, FIRST), (THIRD, SECOND)):
            self.auto.new_child(parent)
            self.event("SessionStart", id_=id_)
            self.auto.poll(now=0)
        self.assertEqual(history_sources(THIRD, self.home), [THIRD, SECOND, FIRST])

    def test_stale_generation_events_are_ignored(self):
        old = self.auto.directory
        self.auto.new_child()
        (old / "late.json").write_text(json.dumps({"event": "SessionStart", "session_id": FIRST,
                                                  "cwd": str(self.home)}))
        self.assertIsNone(self.auto.poll(now=10))
        self.assertIsNone(self.auto.id)

    def test_control_c_cancels_even_a_failure_event_not_yet_consumed(self):
        self.event("SessionStart")
        self.auto.poll(now=0)
        self.failed()
        self.auto.cancel()
        self.assertIsNone(self.auto.poll(now=10))
        self.assertIsNone(self.auto.poll(now=20))
        self.event("UserPromptSubmit", turn_id="turn-2", prompt="new request")
        self.failed(turn="turn-2")
        self.auto.poll(now=21)
        self.assertEqual(self.auto.poll(now=23), FIRST)

    def test_control_c_rejects_queued_submissions_at_or_before_cancel_boundary(self):
        for submitted_at in (199, 200, 201):
            with self.subTest(submitted_at=submitted_at):
                self.auto.new_child()
                self.event("SessionStart", timestamp=100)
                self.auto.poll(now=0)
                self.event("UserPromptSubmit", turn_id="turn-2", timestamp=submitted_at)
                with patch("xingchi_auto.perf_counter_ns", return_value=200):
                    self.auto.cancel()
                self.failed(turn="turn-2", timestamp=300)
                self.assertIsNone(self.auto.poll(now=10))
                expected = FIRST if submitted_at > 200 else None
                self.assertEqual(self.auto.poll(now=20), expected)
                self.assertEqual(self.auto.cancelled, submitted_at <= 200)

    def test_stale_submission_arriving_after_cancel_cannot_reenable_recovery(self):
        self.event("SessionStart", timestamp=100)
        self.auto.poll(now=0)
        queued = self.event("UserPromptSubmit", turn_id="old-turn", timestamp=150)
        held = queued.with_suffix(".held")
        queued.rename(held)
        with patch("xingchi_auto.perf_counter_ns", return_value=200):
            self.auto.cancel()
        self.auto.poll(now=1)
        held.rename(queued)
        self.failed(turn="old-turn", timestamp=300)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertIsNone(self.auto.poll(now=20))
        self.assertTrue(self.auto.cancelled)
        self.event("UserPromptSubmit", turn_id="new-turn", timestamp=400)
        self.failed(turn="new-turn", timestamp=500)
        self.auto.poll(now=30)
        self.assertEqual(self.auto.poll(now=31), FIRST)

    def test_newer_submission_published_after_its_failure_still_reenables(self):
        self.event("SessionStart", timestamp=100)
        self.auto.poll(now=0)
        with patch("xingchi_auto.perf_counter_ns", return_value=200):
            self.auto.cancel()
        submitted = self.event("UserPromptSubmit", turn_id="new-turn", timestamp=300)
        held = submitted.with_suffix(".held")
        submitted.rename(held)
        self.failed(turn="new-turn", timestamp=400)
        self.assertIsNone(self.auto.poll(now=10))
        held.rename(submitted)
        self.assertIsNone(self.auto.poll(now=20))
        self.assertEqual(self.auto.poll(now=21), FIRST)

    def test_late_interrupt_suppresses_cap_without_a_newer_submission(self):
        self.event("SessionStart", timestamp=100)
        self.auto.poll(now=0)
        interrupted = self.event("Interrupt", timestamp=200)
        held = interrupted.with_suffix(".held")
        interrupted.rename(held)
        self.failed(timestamp=300)
        self.auto.poll(now=10)
        held.rename(interrupted)
        self.assertIsNone(self.auto.poll(now=11))
        self.assertIsNone(self.auto.poll(now=20))
        self.assertTrue(self.auto.cancelled)

    def test_late_old_interrupt_preserves_cap_after_a_newer_submission(self):
        self.event("SessionStart", timestamp=100)
        self.auto.poll(now=0)
        interrupted = self.event("Interrupt", timestamp=200)
        held = interrupted.with_suffix(".held")
        interrupted.rename(held)
        self.event("UserPromptSubmit", turn_id="new-turn", timestamp=300)
        self.failed(turn="new-turn", timestamp=400)
        self.auto.poll(now=10)
        held.rename(interrupted)
        self.assertEqual(self.auto.poll(now=11), FIRST)
        self.assertFalse(self.auto.cancelled)

    def test_tied_mtimes_and_reverse_filenames_do_not_drop_cap(self):
        registration = self.event("SessionStart", timestamp=100)
        failure = self.failed(timestamp=200)
        self.tied_files(registration, failure)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertEqual(self.auto.poll(now=11), FIRST)

    def test_cap_before_late_registration_is_buffered_across_polls(self):
        self.failed(timestamp=100)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertIsNone(self.auto.id)
        self.event("SessionStart", timestamp=200)
        self.assertIsNone(self.auto.poll(now=20))
        self.assertEqual(self.auto.poll(now=21), FIRST)

    def test_cap_timestamp_before_registration_survives_tied_mtimes(self):
        failure = self.failed(timestamp=100)
        registration = self.event("SessionStart", timestamp=200)
        self.tied_files(registration, failure)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertEqual(self.auto.poll(now=11), FIRST)

    def test_late_registration_keeps_cancellation_and_exact_session_isolation(self):
        self.event("UserPromptSubmit", timestamp=100)
        self.failed(timestamp=150)
        self.failed(id_=SECOND, timestamp=160)
        self.auto.poll(now=0)
        with patch("xingchi_auto.perf_counter_ns", return_value=200):
            self.auto.cancel()
        self.event("SessionStart", timestamp=300)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertIsNone(self.auto.poll(now=20))
        self.assertTrue(self.auto.cancelled)
        self.event("UserPromptSubmit", id_=SECOND, timestamp=400)
        self.failed(timestamp=500)
        self.assertIsNone(self.auto.poll(now=30))
        self.assertIsNone(self.auto.poll(now=40))

    def test_delayed_old_failure_cannot_rearm_after_later_success(self):
        self.event("SessionStart", timestamp=100)
        self.auto.poll(now=0)
        old = self.failed(turn="old-turn", timestamp=200)
        held = old.with_suffix(".held")
        old.rename(held)
        self.event("UserPromptSubmit", turn_id="new-turn", timestamp=300)
        self.event(status="completed", turn_id="new-turn", timestamp=400)
        self.auto.poll(now=10)
        held.rename(old)
        self.assertIsNone(self.auto.poll(now=20))
        self.assertIsNone(self.auto.poll(now=30))
        self.assertEqual(self.auto.failures, 0)

    def test_completion_wins_clock_tie_with_failure_published_in_later_poll(self):
        self.event("SessionStart", timestamp=100)
        self.auto.poll(now=0)
        old = self.failed(turn="old-turn", timestamp=200)
        held = old.with_suffix(".held")
        old.rename(held)
        self.event(status="completed", turn_id="new-turn", timestamp=200)
        self.auto.failures = 2
        self.auto.poll(now=10)
        held.rename(old)
        self.assertIsNone(self.auto.poll(now=20))
        self.assertIsNone(self.auto.poll(now=30))
        self.assertEqual(self.auto.failures, 0)

    def test_delayed_old_completion_does_not_clear_newer_cap(self):
        self.event("SessionStart", timestamp=100)
        self.auto.poll(now=0)
        completed = self.event(status="completed", turn_id="old-turn", timestamp=200)
        held = completed.with_suffix(".held")
        completed.rename(held)
        self.event("UserPromptSubmit", turn_id="new-turn", timestamp=300)
        self.failed(turn="new-turn", timestamp=400)
        self.auto.poll(now=10)
        held.rename(completed)
        self.assertEqual(self.auto.poll(now=11), FIRST)

    def test_equal_event_timestamps_use_lifecycle_order_and_interrupt_wins(self):
        events = [self.event("SessionStart", timestamp=100),
                  self.event("UserPromptSubmit", timestamp=100),
                  self.failed(timestamp=100),
                  self.event(status="completed", timestamp=100),
                  self.event("Interrupt", timestamp=100)]
        self.tied_files(*events)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertIsNone(self.auto.poll(now=20))
        self.assertTrue(self.auto.cancelled)
        self.assertEqual(self.auto.failures, 0)

    def test_interrupt_uses_event_time_so_newer_submission_can_reenable(self):
        self.event("SessionStart", timestamp=100)
        self.event("Interrupt", timestamp=200)
        self.event("UserPromptSubmit", turn_id="new-turn", timestamp=300)
        self.failed(turn="new-turn", timestamp=400)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertEqual(self.auto.poll(now=11), FIRST)

    def test_duplicate_and_other_session_registration_do_not_reset_pending_cap(self):
        self.event("SessionStart", timestamp=100)
        self.failed(timestamp=200)
        self.auto.poll(now=10)
        self.event("SessionStart", timestamp=300)
        self.event("SessionStart", id_=SECOND, timestamp=400)
        self.assertEqual(self.auto.poll(now=11), FIRST)
        self.assertEqual(self.auto.id, FIRST)

    def test_separate_hook_processes_record_monotonic_order_with_atomic_files(self):
        command = [sys.executable, "-B", "-c", (
            "import sys; "
            f"sys.path.insert(0, {str(ROOT / 'bin')!r}); "
            "from xingchi_auto import record_event; record_event()"
        )]
        paths = []
        timestamps = []
        for name, extra in (
            ("SessionStart", {}),
            ("PostModelRequest", {"status": "failed", "turn_id": "turn-1",
                                  "error": "session_request_limit_exceeded"}),
        ):
            previous = set(self.auto.directory.glob("*.json"))
            result = subprocess.run(
                command, input=json.dumps({"hook_event_name": name, "session_id": FIRST,
                                           "cwd": str(self.home), **extra}),
                env={**os.environ, "XINGCHI_INHERIT_EVENTS": str(self.auto.directory),
                     "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            path = (set(self.auto.directory.glob("*.json")) - previous).pop()
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(record["timestamp_ns"], int)
            timestamps.append(record["timestamp_ns"])
            paths.append(path)
            self.assertFalse(list(self.auto.directory.glob("*.tmp")))
        self.assertLess(timestamps[0], timestamps[1])
        self.tied_files(*paths)
        self.assertIsNone(self.auto.poll(now=10))
        self.assertEqual(self.auto.poll(now=11), FIRST)

    def test_busy_history_store_retries_without_losing_the_capped_session(self):
        self.event("SessionStart")
        self.failed()
        self.auto.poll(now=0)
        self.assertEqual(self.auto.poll(now=1), FIRST)
        self.auto.retry(FIRST, now=1)
        self.assertIsNone(self.auto.poll(now=2))
        self.assertEqual(self.auto.poll(now=4), FIRST)
        self.assertEqual(self.auto.failures, 1)

    def test_lineage_write_failure_is_reported_instead_of_silently_losing_history(self):
        self.auto.new_child(FIRST)
        self.event("SessionStart", id_=SECOND)
        with patch("xingchi_auto.remember_parent", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "could not preserve the history chain"):
                self.auto.poll(now=0)
        self.assertTrue(self.auto.blocked)

    def test_repeated_immediate_caps_back_off_instead_of_an_infinite_loop(self):
        for index, id_ in enumerate((FIRST, SECOND, THIRD)):
            self.auto.new_child()
            self.event("SessionStart", id_=id_)
            self.failed(id_=id_)
            self.auto.poll(now=index * 10)
            self.assertEqual(self.auto.poll(now=index * 10 + 8), id_)
        self.auto.new_child()
        self.event("SessionStart")
        self.failed()
        self.auto.poll(now=30)
        with self.assertRaisesRegex(RuntimeError, "endless restart loop"):
            self.auto.poll(now=40)
        self.assertTrue(self.auto.blocked)
        self.event(status="completed")
        self.auto.poll(now=41)
        self.assertEqual(self.auto.failures, 0)

    def test_hook_records_never_store_error_bodies_or_prompt_secrets(self):
        self.event(status="failed", error="secret-value session_turn_limit_exceeded",
                   prompt="private prompt", token_usage={"input_tokens": 2})
        text = next(self.auto.directory.glob("*.json")).read_text()
        self.assertNotIn("secret-value", text)
        self.assertNotIn("private prompt", text)
        self.assertIn("session_turn_limit_exceeded", text)

    def test_hook_configuration_preserves_existing_handlers_and_encodes_toml(self):
        codex_home = self.home / "codex"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            '[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\ntype="command"\ncommand="existing-hook"\n')
        options = hook_options(ROOT / "bin/xingchi-codex-runner.py", [], codex_home)
        values = {tomllib.loads(options[i + 1])["hooks"].popitem()[0]:
                  tomllib.loads(options[i + 1])["hooks"].popitem()[1]
                  for i, arg in enumerate(options[:-1]) if arg == "-c"}
        self.assertEqual(values["SessionStart"][0]["hooks"][0]["command"], "existing-hook")
        self.assertIn("--inherit-event", values["SessionStart"][1]["hooks"][0]["command"])
        for event, handlers in values.items():
            with self.subTest(event=event):
                # The cap detector must survive cold shell/Python startup,
                # while still bounding a genuinely stuck hook process.
                self.assertEqual(handlers[-1]["hooks"][0]["timeout"],
                                 3 if event == "Interrupt" else 10)

    def test_opt_out_does_not_add_hooks(self):
        with automatic_inheritance(Path("runner.py"), [], self.home,
                                   {"XINGCHI_AUTO_INHERIT": "0"}) as (auto, hooks, env):
            self.assertIsNone(auto)
            self.assertEqual(hooks, [])
            self.assertNotIn("XINGCHI_INHERIT_EVENTS", env)

    def test_history_tool_reads_original_session_and_all_pages_after_two_rollovers(self):
        remember_parent(SECOND, FIRST, self.home)
        remember_parent(THIRD, SECOND, self.home)
        request = Mock(side_effect=[{"thread": {"id": FIRST, "cwd": str(self.home)}},
                                    {"data": [{"id": "old-turn", "text": "original user request"}],
                                     "nextCursor": "older-original-page"}])

        @contextmanager
        def history(_):
            yield request

        message = {"id": 1, "method": "tools/call", "params": {"name": "read_saved_history",
                   "arguments": {"session_id": FIRST, "cursor": "original-page"}}}
        output = StringIO()
        with patch("xingchi_history.local_history", history), patch("pathlib.Path.cwd", return_value=self.home), \
                patch("sys.stdin", StringIO(json.dumps(message))), patch("sys.stdout", output):
            serve_history(THIRD, lambda: [])
        result = json.loads(output.getvalue())["result"]
        self.assertFalse(result["isError"])
        page = json.loads(result["content"][0]["text"])
        self.assertEqual(page["availableSessionIds"], [THIRD, SECOND, FIRST])
        self.assertEqual(page["nextCursor"], "older-original-page")
        self.assertIn("original user request", str(page["data"]))

    def test_lineage_rejects_cycles_and_cross_directory_reads(self):
        remember_parent(SECOND, FIRST, self.home)
        with self.assertRaisesRegex(ValueError, "cycle"):
            remember_parent(FIRST, SECOND, self.home)
        with self.assertRaisesRegex(ValueError, "another directory"):
            history_sources(SECOND, self.home / "other")


if __name__ == "__main__":
    unittest.main()
