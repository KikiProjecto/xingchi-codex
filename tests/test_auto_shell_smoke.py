"""Real automatic rollover after install.sh, including Windows MSYS installs."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

import test_auto_smoke as auto_smoke
from test_install_shell import _find_shell


ROOT = Path(__file__).resolve().parents[1]
SHELL = _find_shell()


@unittest.skipUnless(SHELL, "a POSIX or Git-distribution shell is not installed")
class ShellAutoSmokeTests(auto_smoke.AutoSmokeTests):
    """Keep the genuine two-rollover/original-history test; change its installer."""

    def install(self):
        real_codex = shutil.which("codex", path=self.env["PATH"])
        if not real_codex:
            self.skipTest("the real Codex CLI is not installed")
        command = [real_codex]
        if os.name == "nt" and Path(real_codex).suffix.lower() in {".cmd", ".bat"}:
            # MSYS cannot execute npm's batch shim directly. Use the same Node
            # entry point as the production runner, with proper native argv.
            entry = Path(real_codex).parent / "node_modules/@openai/codex/bin/codex.js"
            node = shutil.which("node", path=self.env["PATH"])
            if not entry.is_file() or not node:
                self.skipTest("Windows shell smoke needs a native Codex exe or npm's Node entry point")
            command = [node, str(entry)]
        elif os.name != "nt":
            entry = Path(real_codex).resolve()
            if entry.suffix == ".js":
                node = shutil.which("node", path=self.env["PATH"])
                if not node:
                    self.skipTest("POSIX shell smoke needs Node for npm's Codex entry point")
                command = [str(Path(node).resolve()), str(entry)]

        guard = self.home / "guard"
        guard.mkdir(exist_ok=True)
        tools = self.home / "shell-tools"
        tools.mkdir()
        blocked = self.home / "forbidden-package-install.txt"
        forbidden = (
            '#!/bin/sh\nprintf "%s\\n" "$0 $*" > "$XINGCHI_TEST_PACKAGE_LOG"\n'
            'echo "Unexpected package manager in shell smoke test" >&2\nexit 97\n'
        )
        for name in ("npm", "npx", "sudo", "winget"):
            for directory in (guard, tools):
                script = directory / name
                script.write_text(forbidden, encoding="utf-8", newline="\n")
                script.chmod(0o755)
                (directory / (name + ".cmd")).write_text(
                    '@echo off\necho %*>"%XINGCHI_TEST_PACKAGE_LOG%"\n'
                    'echo Unexpected package manager in shell smoke test 1>&2\nexit /b 97\n',
                    encoding="utf-8",
                )
        self.env["PATH"] = str(guard) + os.pathsep + self.env["PATH"]
        self.env["XINGCHI_TEST_PACKAGE_LOG"] = str(blocked)
        for name in ("APPDATA", "LOCALAPPDATA"):
            directory = self.home / name.lower()
            directory.mkdir(exist_ok=True)
            self.env[name] = str(directory)
        self.addCleanup(lambda: self.assertFalse(blocked.exists(), "a package manager was invoked"))

        # The wrapper is deliberately version-only. All real TUI and history
        # subprocesses retain the fixture's native CLI PATH after installation.
        proxy = tools / "codex-version.py"
        proxy.write_text(
            "import subprocess, sys\n"
            "if sys.argv[1:] != ['--version']:\n"
            "    raise SystemExit('shell installer proxy only permits --version')\n"
            f"raise SystemExit(subprocess.call({command!r} + sys.argv[1:]))\n",
            encoding="utf-8",
        )
        wrappers = {
            "python3": '#!/bin/sh\nexec "$XINGCHI_TEST_PYTHON" "$@"\n',
            "codex": '#!/bin/sh\nexec python3 "$XINGCHI_TEST_CODEX_PROXY" "$@"\n',
        }
        for name, text in wrappers.items():
            path = tools / name
            path.write_text(text, encoding="utf-8", newline="\n")
            path.chmod(0o755)

        env = {key: value for key, value in self.env.items() if key not in {"BASH_ENV", "ENV", "CDPATH"}}
        env.update({
            "HOME": self.home.as_posix(),
            "CODEX_HOME": (self.home / ".codex").as_posix(),
            "XINGCHI_HOME": (self.home / ".xingchi").as_posix(),
            "XINGCHI_BIN": (self.home / "bin").as_posix(),
            "XINGCHI_TEST_PYTHON": Path(sys.executable).as_posix(),
            "XINGCHI_TEST_SHELL_TOOLS": tools.as_posix(),
            "XINGCHI_TEST_CODEX_PROXY": proxy.as_posix(),
            "XINGCHI_TEST_PACKAGE_LOG": blocked.as_posix(),
            "SHELL": "/bin/bash",
        })
        prefix = (
            'tools="$XINGCHI_TEST_SHELL_TOOLS"; '
            'if command -v cygpath >/dev/null 2>&1; then tools=$(cygpath -u "$tools"); fi; '
            'export PATH="$tools:/usr/bin:/bin"; exec /bin/sh "$@"'
        )
        result = subprocess.run(
            [SHELL, "-c", prefix, "isolated-shell-smoke", (ROOT / "install.sh").as_posix(), "--yes"],
            cwd=ROOT, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("codex already installed:", result.stdout)
        self.assertFalse(blocked.exists(), "the shell installer invoked a package manager")
        for directory in (self.home / "bin", self.home / ".xingchi/bin"):
            self.assertTrue((directory / "xingchi_auto.py").is_file())
        return [sys.executable, str(self.home / "bin/xingchi-codex-runner.py")]


if __name__ == "__main__":
    unittest.main()
