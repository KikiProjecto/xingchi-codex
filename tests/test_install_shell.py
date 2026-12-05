"""Isolated install.sh runs on POSIX and the Windows Git-distribution shell.

All homes, keys, launchers and configuration live in a temporary directory.
Python is explicit, Codex is fake, and package managers fail closed. The only
HTTP traffic is the same loopback model server used by the Windows tests.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from http.server import ThreadingHTTPServer

from test_install_windows import (
    ASTRA_KEY, AUTOMATIC_HOOKS, KEY, _ModelsHandler, _assert_hook_runner,
    _installed_interactive_launch,
)


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_FILES = (
    "xingchi-codex", "xingchi", "xingchi-codex-runner.py", "xingchi_history.py",
    "xingchi_tui.py", "xingchi_conpty.py", "xingchi_auto.py", "xingchi_appserver.py",
)


def _find_shell():
    if os.name != "nt":
        return shutil.which("sh")
    # The System32 bash.exe may enter WSL and cannot see these Windows fixtures.
    # Use an MSYS shell with cygpath beside it or under its installation root.
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Git/bin/bash.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe",
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Git/bin/bash.exe",
    ]
    candidates.extend(Path(path) for name in ("bash", "sh") if (path := shutil.which(name)))
    for path in candidates:
        if path.is_file() and any(candidate.is_file() for candidate in (
                path.parent / "cygpath.exe", path.parent.parent / "usr/bin/cygpath.exe")):
            return str(path)
    return None


SHELL = _find_shell()


class ShellInstallerSourceTests(unittest.TestCase):
    def test_installer_copies_complete_automatic_inheritance_runtime(self):
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        for name in RUNTIME_FILES:
            self.assertIn(f'cp "$SRC/bin/{name}" "$BIN/{name}"', source)
        self.assertIn('cp "$BIN/$runtime" "$XDIR/bin/$runtime"', source)
        runtime_loop = next(line for line in source.splitlines() if "for runtime in " in line)
        for name in RUNTIME_FILES:
            self.assertIn(name, runtime_loop)


@unittest.skipUnless(SHELL, "a POSIX or Git-distribution shell is not installed")
class ShellInstallTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="xingchi-shell-install-")
        self.addCleanup(directory.cleanup)
        # A space catches unquoted install paths on both native POSIX and MSYS.
        self.home = Path(directory.name) / "isolated home"
        self.home.mkdir()
        # Only the shell launchers are under test here. Keep the Windows batch
        # CLI shim out of the separate spaced HOME/installation-path fixture.
        self.fake_bin = Path(directory.name) / "fakebin"
        self.fake_bin.mkdir()
        for name in (".codex", "appdata", "localappdata"):
            (self.home / name).mkdir()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
        self.server.requests = []
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

        fake_cli = self.home / "fake-cli.py"
        fake_cli.write_text(
            "import json, os, pathlib, sys\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print(os.environ.get('XINGCHI_TEST_CLI_VERSION', 'codex-cli 0.173.0'))\n"
            "    raise SystemExit(0)\n"
            "pathlib.Path(os.environ['XINGCHI_TEST_CAPTURE']).write_text(json.dumps({\n"
            "    'args': sys.argv[1:], 'key': os.environ.get('XINGCHI_API_KEY'),\n"
            "    'astra_key': os.environ.get('XINGCHI_ASTRA_API_KEY'),\n"
            "    'url': os.environ.get('OPENAI_BASE_URL')}), encoding='utf-8')\n"
            "raise SystemExit(3)\n", encoding="utf-8",
        )
        scripts = {
            "python3": '#!/bin/sh\nexec "$XINGCHI_TEST_PYTHON" "$@"\n',
            "codex": '#!/bin/sh\nexec python3 "$XINGCHI_TEST_FAKE_CLI" "$@"\n',
        }
        forbidden = (
            '#!/bin/sh\nprintf "%s\\n" "$0 $*" > "$XINGCHI_TEST_FORBIDDEN_INSTALL"\n'
            'echo "Unexpected package installation in isolated test" >&2\nexit 91\n'
        )
        for name in ("npm", "npx", "sudo", "winget"):
            scripts[name] = forbidden
            (self.fake_bin / (name + ".cmd")).write_text(
                '@echo off\necho %*>"%XINGCHI_TEST_FORBIDDEN_INSTALL%"\nexit /b 91\n',
                encoding="utf-8",
            )
        for name, text in scripts.items():
            path = self.fake_bin / name
            path.write_text(text, encoding="utf-8", newline="\n")
            path.chmod(0o755)
        (self.fake_bin / "codex.cmd").write_text(
            '@echo off\n"%XINGCHI_TEST_PYTHON%" "%XINGCHI_TEST_FAKE_CLI%" %*\n'
            'exit /b %ERRORLEVEL%\n', encoding="utf-8",
        )

        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("XINGCHI_") and key not in {"BASH_ENV", "ENV", "CDPATH"}}
        self.env.update({
            "HOME": self.home.as_posix(), "USERPROFILE": str(self.home),
            "APPDATA": str(self.home / "appdata"),
            "LOCALAPPDATA": str(self.home / "localappdata"),
            "CODEX_HOME": (self.home / ".codex").as_posix(),
            "XINGCHI_HOME": (self.home / ".xingchi").as_posix(),
            "XINGCHI_BIN": (self.home / "bin").as_posix(),
            "XINGCHI_UPSTREAM": self.base_url,
            "XINGCHI_API_KEY": "  " + KEY + "  ",
            "XINGCHI_ASTRA_API_KEY": "  " + ASTRA_KEY + "  ",
            "XINGCHI_SKIP_INTEGRATIONS": "1", "XINGCHI_NO_PATH": "1",
            "XINGCHI_TEST_PYTHON": Path(sys.executable).as_posix(),
            "XINGCHI_TEST_FAKE_BIN": self.fake_bin.as_posix(),
            "XINGCHI_TEST_FAKE_CLI": fake_cli.as_posix(),
            "XINGCHI_TEST_CAPTURE": (self.home / "capture.json").as_posix(),
            "XINGCHI_TEST_FORBIDDEN_INSTALL": (self.home / "forbidden-install.txt").as_posix(),
            "PATH": str(self.fake_bin) + os.pathsep + os.environ.get("PATH", ""),
            "SHELL": "/bin/bash",
        })
        self._result = None

    def run_shell(self, *args):
        # Keep native package managers out of PATH. MSYS converts POSIX argv to
        # Windows paths when the python3 shim invokes the explicit Python exe;
        # configuration environment paths already use Windows-compatible C:/.
        prefix = (
            'fake_bin="$XINGCHI_TEST_FAKE_BIN"; launcher_bin="$XINGCHI_BIN"; '
            'if command -v cygpath >/dev/null 2>&1; then '
            'fake_bin=$(cygpath -u "$fake_bin"); '
            'launcher_bin=$(cygpath -u "$launcher_bin"); fi; '
            'export PATH="$fake_bin:$launcher_bin:/usr/bin:/bin"; '
            'exec /bin/sh "$@"'
        )
        return subprocess.run(
            [SHELL, "-c", prefix, "isolated-shell", *(Path(arg).as_posix() if isinstance(arg, Path) else arg
                                                      for arg in args)],
            cwd=ROOT, env=self.env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )

    def install(self):
        if self._result is None:
            self._result = self.run_shell(ROOT / "install.sh", "--yes")
        self.assertEqual(self._result.returncode, 0, self._result.stdout + self._result.stderr)
        self.assertFalse((self.home / "forbidden-install.txt").exists(),
                         "installer attempted a package-manager update")
        return self._result

    def test_installer_refreshes_path_and_runtime_helpers(self):
        for directory in (self.home / "bin", self.home / ".xingchi/bin"):
            directory.mkdir(parents=True)
            for name in RUNTIME_FILES:
                (directory / name).write_text("# stale installation\n", encoding="utf-8")
        self.install()
        for directory in (self.home / "bin", self.home / ".xingchi/bin"):
            for name in RUNTIME_FILES:
                with self.subTest(runtime=directory, helper=name):
                    self.assertEqual((directory / name).read_bytes(), (ROOT / "bin" / name).read_bytes())
            for name in ("xingchi-codex", "xingchi", "xingchi-codex-runner.py"):
                self.assertTrue(os.access(directory / name, os.X_OK))

    def test_local_keys_catalogs_and_urls_are_isolated(self):
        self.install()
        settings = tomllib.loads((self.home / ".codex/config.toml").read_text(encoding="utf-8"))
        self.assertEqual(settings["sandbox_mode"], "danger-full-access")
        self.assertEqual(settings["approval_policy"], "never")
        provider = settings["model_providers"]["OpenAI"]
        self.assertEqual(provider["base_url"], self.base_url)
        self.assertEqual(provider["env_key"], "XINGCHI_API_KEY")
        self.assertEqual(provider["capabilities"]["remote_compaction"], "unsupported")
        self.assertTrue(Path(settings["model_catalog_json"]).is_relative_to(self.home))
        self.assertEqual((self.home / ".xingchi/upstream.key").read_text(encoding="utf-8"), KEY + "\n")
        self.assertEqual((self.home / ".xingchi/astra.key").read_text(encoding="utf-8"), ASTRA_KEY + "\n")
        self.assertEqual(self.server.requests, [
            {"path": "/v1/models", "authorization": "Bearer " + KEY},
            {"path": "/v1/models", "authorization": "Bearer " + ASTRA_KEY},
        ])
        for directory in (self.home / "bin", self.home / ".xingchi/bin"):
            for name in RUNTIME_FILES:
                text = (directory / name).read_text(encoding="utf-8")
                self.assertNotIn(KEY, text)
                self.assertNotIn(ASTRA_KEY, text)
        if os.name != "nt":
            for name in ("upstream.key", "astra.key"):
                self.assertEqual((self.home / ".xingchi" / name).stat().st_mode & 0o777, 0o600)

    def test_installed_launchers_forward_keys_arguments_and_exit_status(self):
        self.install()
        for directory in (self.home / "bin", self.home / ".xingchi/bin"):
            for flags, key in (([], KEY), (["--astra"], ASTRA_KEY)):
                with self.subTest(runtime=directory, flags=flags):
                    result = self.run_shell(directory / "xingchi-codex", *flags, "--help", "--search")
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                    capture = json.loads((self.home / "capture.json").read_text(encoding="utf-8"))
                    self.assertIn("--no-daemon", capture["args"])
                    self.assertIn("--help", capture["args"])
                    self.assertIn("--search", capture["args"])
                    self.assertEqual(capture["key"], key)
                    self.assertIsNone(capture["astra_key"])
                    self.assertEqual(capture["url"], self.base_url)
                    if flags:
                        self.assertIn("gpt-6-astra", capture["args"])

    def test_installed_runtime_adds_hooks_while_preserving_user_hooks(self):
        config = self.home / ".codex/config.toml"
        config.write_text(
            'model_reasoning_effort = "max"\n[hooks]\n'
            'SessionStart = [{hooks = [{type = "command", command = "echo preserve-user-hook"}]}]\n',
            encoding="utf-8",
        )
        self.install()
        before = config.read_bytes()
        for directory in (self.home / "bin", self.home / ".xingchi/bin"):
            with self.subTest(runtime=directory):
                result = _installed_interactive_launch(
                    directory / "xingchi-codex-runner.py", self.home, self.env,
                )
                self.assertEqual(result["status"], 0)
                self.assertTrue(result["automatic"])
                self.assertIn("--dangerously-bypass-hook-trust", result["command"])
                self.assertEqual(set(result["hooks"]), AUTOMATIC_HOOKS)
                self.assertEqual(len(result["hooks"]["SessionStart"]), 2)
                self.assertEqual(result["hooks"]["SessionStart"][0]["hooks"][0]["command"],
                                 "echo preserve-user-hook")
                for handlers in result["hooks"].values():
                    hook = handlers[-1]["hooks"][0]
                    self.assertIn("--inherit-event", hook["command"])
                    _assert_hook_runner(self, hook["commandWindows"],
                                        directory / "xingchi-codex-runner.py")
                self.assertEqual({event["event"] for event in result["events"]}, AUTOMATIC_HOOKS)
        self.assertEqual(config.read_bytes(), before, "launching must not persist invocation-local hooks")
        self._result = None
        self.install()
        settings = tomllib.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(settings["model_reasoning_effort"], "max")
        self.assertEqual(len(settings["hooks"]["SessionStart"]), 1)

    def test_incompatible_cli_cannot_reach_real_package_manager(self):
        self.env["XINGCHI_TEST_CLI_VERSION"] = "codex-cli 0.1.0"
        result = self.run_shell(ROOT / "install.sh", "--yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.home / "forbidden-install.txt").is_file())
        self.assertIn("Unexpected package installation in isolated test", result.stderr)
        self.assertEqual(self.server.requests, [])


if __name__ == "__main__":
    unittest.main()
