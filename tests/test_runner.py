"""Cross-platform launcher permissions and Windows argument transport."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
SPEC = importlib.util.spec_from_file_location("xingchi_runner_tests", ROOT / "bin/xingchi-codex-runner.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)
FULL = "--dangerously-bypass-approvals-and-sandbox"


class PermissionDefaultTests(unittest.TestCase):
    def test_lifecycle_hooks_override_user_arrays_without_becoming_prompt_text(self):
        explicit = ["-c", "hooks.PostModelRequest=[]"]
        merged = ["-c", 'hooks.PostModelRequest=[{hooks=[{type="command",command="detector"}]}]']
        for prompt in ([], ["--", "continue this task"]):
            with self.subTest(prompt=prompt):
                args = runner.with_hook_options([*explicit, *prompt], merged)
                boundary = args.index("--") if "--" in args else len(args)
                effective = {}
                for index, arg in enumerate(args[:boundary - 1]):
                    if arg == "-c":
                        effective.update(tomllib.loads(args[index + 1])["hooks"])
                self.assertEqual(effective["PostModelRequest"][0]["hooks"][0]["command"], "detector")
                if prompt:
                    self.assertEqual(args[boundary:], prompt)

    def test_rollover_replaces_the_launch_model_instead_of_repeating_it(self):
        for selected in (["-m", "old"], ["--model", "old"], ["--model=old"], ["-mold"],
                         ["-c", 'model="old"'], ["--config=model=old"]):
            with self.subTest(selected=selected):
                self.assertEqual(runner.replace_model([*selected, "--search"], "new"),
                                 ["--search", "-m", "new"])
        self.assertEqual(runner.replace_model(["-C", "-model-directory", "-c", 'model_reasoning_effort="max"'], "new"),
                         ["-C", "-model-directory", "-c", 'model_reasoning_effort="max"', "-m", "new"])

    def test_ordinary_agent_launches_default_to_full_access(self):
        for args in ([], ["-m", "gpt-6.1-sol"], ["exec", "do work"], ["resume", "--last"],
                     ["fork", "--last"], ["--", "a prompt"], ["prompt mentions --sandbox=read-only"]):
            with self.subTest(args=args):
                self.assertEqual(runner.permission_defaults(args), [FULL, *args])

    def test_explicit_permission_flags_and_config_remain_authoritative(self):
        for args in (["-s", "read-only"], ["--sandbox=read-only"], ["-a", "on-request"],
                     ["--approve-for-me"], [FULL], ["-c", 'sandbox_mode="read-only"'],
                     ["--config=approval_policy=on-request"], ["exec", "-s", "read-only", "task"],
                     ["resume", "session-id", "-a", "on-request"], ["--", "--sandbox=read-only"]):
            with self.subTest(args=args):
                expected = [FULL, *args] if args[0] == "--" else args
                self.assertEqual(runner.permission_defaults(args), expected)

    def test_flag_like_model_and_directory_values_are_opaque(self):
        args = ["-m", "--sandbox=read-only", "-C", "-some-directory", "-c", "model_reasoning_effort=high"]
        self.assertEqual(runner.permission_defaults(args), [FULL, *args])

    def test_read_only_administration_and_help_are_not_modified(self):
        for args in (["--help"], ["--version"], ["app-server", "--listen", "stdio://"],
                     ["doctor"], ["mcp", "list"]):
            self.assertEqual(runner.permission_defaults(args), args)

    @unittest.skipUnless(os.name == "nt", "Windows npm shim transport")
    def test_npm_shim_uses_node_with_unmodified_quoted_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            entry = home / "node_modules/@openai/codex/bin/codex.js"
            entry.parent.mkdir(parents=True)
            entry.write_text("// npm entry point\n")
            payload = 'hooks.SessionStart=[{hooks=[{command="a b"}]}]'
            with patch.dict(os.environ, {"XINGCHI_CODEX_BIN": str(home / "codex.cmd")}), \
                    patch.object(runner.shutil, "which", return_value="node.exe"):
                command = runner.codex_command(["-c", payload])
            self.assertEqual(command[:2], ["node.exe", str(entry)])
            self.assertEqual(command[-2:], ["-c", payload])


@unittest.skipUnless(os.name == "nt", "Windows batch command transport")
class WindowsBatchLauncherTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "custom npm prefix"
        self.home.mkdir()
        self.probe = self.home / "capture args.py"
        self.batch = self.home / "codex.cmd"
        self.batch.write_text(
            f'@echo off\n"{sys.executable}" "{self.probe}" %*\nexit /b %ERRORLEVEL%\n',
            encoding="utf-8",
        )

    def command(self, args):
        with patch.dict(os.environ, {"XINGCHI_CODEX_BIN": str(self.batch)}):
            return runner.codex_command(args)

    def test_batch_path_with_spaces_preserves_arguments_and_exit_code(self):
        self.probe.write_text(
            "import json, sys\nprint(json.dumps(sys.argv[1:]))\nraise SystemExit(3)\n",
            encoding="utf-8",
        )
        args = ["-c", 'model_reasoning_effort="max"', "--", "task with spaces"]
        for suffix in (".cmd", ".bat"):
            with self.subTest(suffix=suffix):
                self.batch = self.batch.rename(self.batch.with_suffix(suffix))
                result = subprocess.run(self.command(args), capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout), ["--no-daemon", FULL, *args])

    def test_batch_path_with_spaces_supports_stdio_history(self):
        self.probe.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    request = json.loads(line)\n"
            "    if 'id' in request:\n"
            "        print(json.dumps({'id': request['id'], 'result': request['params']}), flush=True)\n",
            encoding="utf-8",
        )
        with runner.local_history(self.command(["app-server", "--listen", "stdio://"])) as request:
            self.assertEqual(request("thread/read", threadId="saved-session"),
                             {"threadId": "saved-session"})


if __name__ == "__main__":
    unittest.main()
