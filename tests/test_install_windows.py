"""Windows regression test for install.ps1.

The original Windows installer used ``$Upstream`` for the base URL and
``$upstream`` for the API key. PowerShell variable names are case-insensitive,
so the two were the same variable: storing the key overwrote the URL. The
result was ``base_url = "<api key>"`` in config.toml, ``OPENAI_BASE_URL`` set to
the key in the generated launcher, and a "verification" step that tried to
DNS-resolve the key as a hostname (printed as "could not reach upstream
/models").

These tests pin that down from both ends: statically, that the colliding name
cannot come back, and functionally, that a real installer run puts the key in
the bearer token and nowhere near a URL.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import tomllib
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = Path(__file__).resolve().parents[1]
KEY = "win-test-key-abc123"
ASTRA_KEY = "win-test-astra-key-xyz789"
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
AUTOMATIC_HOOKS = {"SessionStart", "UserPromptSubmit", "PostModelRequest", "Interrupt"}

try:
    import winreg
except ImportError:  # not on Windows
    winreg = None


def _user_path():
    """The user PATH the installer would rewrite, straight from the registry."""
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, "Path")[0]
    except FileNotFoundError:
        return None


def _installer_code():
    """install.ps1 with its comment lines dropped.

    The header comment deliberately names the old $Upstream/$upstream pair, so
    the guard has to look at code only.
    """
    kept = [
        line
        for line in (ROOT / "install.ps1").read_text(encoding="utf-8-sig").splitlines()
        if not line.lstrip().startswith("#")
    ]
    return os.linesep.join(kept)


def _assert_hook_runner(test, command, runner):
    """Check the quoted PowerShell runner argument by canonical filesystem path."""
    match = re.fullmatch(r"& '((?:[^']|'')+)' '((?:[^']|'')+)' '--inherit-event'", command)
    test.assertIsNotNone(match, "hook must quote each PowerShell argument")
    actual = Path(match.group(2).replace("''", "'"))
    test.assertTrue(actual.is_absolute(), "hook runner must use an absolute path")
    # Windows temporary paths may use DOS 8.3 aliases while the runner resolves
    # __file__ to its long path before constructing these hook commands.
    test.assertEqual(actual.resolve(strict=True), Path(runner).resolve(strict=True))


class HookRunnerPathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="xingchi-hook-path-")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "runner's home with spaces"
        self.runners = [self.home / name / "xingchi-codex-runner.py"
                        for name in ("bin", ".xingchi/bin")]
        for runner in self.runners:
            runner.parent.mkdir(parents=True)
            runner.touch()

    @staticmethod
    def command(runner):
        return "& 'python' '" + str(runner).replace("'", "''") + "' '--inherit-event'"

    def test_accepts_exact_runner_with_spaces_and_apostrophes(self):
        for runner in self.runners:
            with self.subTest(runner=runner):
                _assert_hook_runner(self, self.command(runner.resolve()), runner)

    def test_rejects_other_installed_runner(self):
        for expected, other in (self.runners, self.runners[::-1]):
            with self.subTest(expected=expected):
                with self.assertRaises(AssertionError):
                    _assert_hook_runner(self, self.command(other), expected)

    def test_rejects_broken_quoting_and_path_only_in_an_extra_argument(self):
        runner, other = self.runners
        commands = (
            "& 'python' " + str(runner) + " '--inherit-event'",
            "& 'python' '" + str(runner) + "' '--inherit-event'",
            self.command(other) + " '" + str(runner).replace("'", "''") + "'",
        )
        for command in commands:
            with self.subTest(command=command):
                with self.assertRaises(AssertionError):
                    _assert_hook_runner(self, command, runner)

    @unittest.skipUnless(os.name == "nt", "DOS 8.3 aliases require Windows")
    def test_accepts_equivalent_short_and_long_windows_paths(self):
        import ctypes
        from ctypes import wintypes

        short_name = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        short_name.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        short_name.restype = wintypes.DWORD
        runner = self.runners[0].resolve(strict=True)
        size = short_name(str(runner), None, 0)
        self.assertGreater(size, 0, "GetShortPathNameW could not size the runner path")
        buffer = ctypes.create_unicode_buffer(size)
        written = short_name(str(runner), buffer, size)
        self.assertGreater(written, 0, "GetShortPathNameW could not read the runner path")
        self.assertLess(written, size)
        alias = Path(buffer.value)
        if alias == runner:
            self.skipTest("the temporary filesystem does not supply DOS 8.3 aliases")
        for actual, expected in ((runner, alias), (alias, runner)):
            with self.subTest(actual=actual, expected=expected):
                _assert_hook_runner(self, self.command(actual), expected)


def _installed_interactive_launch(runner, home, env):
    """Exercise installed imports and hooks without starting a real model CLI.

    Only terminal detection and the terminal driver are replaced. The installed
    runner builds its real command, registers its hooks, and runs each hook's
    event entry point in an isolated subprocess.
    """
    probe = textwrap.dedent("""\
        import importlib.util, json, os, subprocess, sys, tomllib
        from pathlib import Path
        from unittest.mock import patch

        path = Path(sys.argv[1])
        sys.path.insert(0, str(path.parent))
        spec = importlib.util.spec_from_file_location('installed_runner', path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        captured = {}

        def terminal(command, env, cwd, history_request, fresh_command, **kwargs):
            hooks = {}
            for index, option in enumerate(command[:-1]):
                if option == '-c' and command[index + 1].startswith('hooks.'):
                    hooks.update(tomllib.loads(command[index + 1])['hooks'])
            captured.update(command=command, automatic=kwargs.get('auto') is not None,
                            hooks=hooks, cwd=str(cwd))
            events = Path(env['XINGCHI_INHERIT_EVENTS'])
            for name in ('SessionStart', 'UserPromptSubmit', 'PostModelRequest', 'Interrupt'):
                event = {'hook_event_name': name, 'cwd': str(cwd),
                         'session_id': '11111111-1111-4111-8111-111111111111',
                         'status': 'failed', 'error': 'session_turn_limit_exceeded'}
                result = subprocess.run([sys.executable, str(path), '--inherit-event'],
                                        input=json.dumps(event), env=env,
                                        capture_output=True, text=True, timeout=10)
                if result.returncode:
                    raise RuntimeError(result.stdout + result.stderr)
            captured['events'] = [json.loads(item.read_text(encoding='utf-8'))
                                  for item in events.glob('*.json')]
            return 0

        with patch.object(runner.sys.stdin, 'isatty', return_value=True), \\
             patch.object(runner.sys.stdout, 'isatty', return_value=True), \\
             patch.object(runner, 'run_tui', side_effect=terminal):
            status = runner.run_codex([])
        print(json.dumps(dict(captured, status=status)))
    """)
    probe_env = {**env, "XINGCHI_AUTO_INHERIT": "1",
                 # The terminal probe captures this command without executing it.
                 "XINGCHI_CODEX_BIN": str(Path(home) / "capture-only.exe")}
    probe_env.pop("XINGCHI_INHERIT_EVENTS", None)
    result = subprocess.run(
        [sys.executable, "-c", probe, str(runner)], cwd=home, env=probe_env,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40,
    )
    if result.returncode:
        raise AssertionError("installed runner probe failed\n" + result.stdout + result.stderr)
    return json.loads(result.stdout)


class _ModelsHandler(BaseHTTPRequestHandler):
    """Answers GET /models like the upstream and records what was sent."""

    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            # PowerShell may reset a keep-alive connection it has finished with.
            pass

    def do_GET(self):
        self.server.requests.append(
            {"path": self.path, "authorization": self.headers.get("Authorization")}
        )
        if self.headers.get("Authorization") == "Bearer " + KEY:
            models = ["gpt-6.1-sol"]
        else:
            models = json.loads((ROOT / "lib/model-groups.json").read_text(encoding="utf-8"))["astra"]
        body = json.dumps({"object": "list", "data": [{"id": model} for model in models]}).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionResetError, BrokenPipeError):
            # PowerShell can reset a reused connection after reading the body.
            pass

    def log_message(self, *args):
        pass


class InstallerSourceTests(unittest.TestCase):
    """Static guards: these run on every platform, no PowerShell needed."""

    def test_powershell_installer_is_ascii_without_a_bom(self):
        # A BOM survives irm's text decoding and becomes a command in iex.
        # ASCII also works with Windows PowerShell 5.1's legacy file encoding.
        source = (ROOT / "install.ps1").read_bytes()
        self.assertFalse(source.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(source.isascii())

    def test_no_case_colliding_url_and_key_variables(self):
        # To PowerShell, $Upstream and $upstream are one variable. Any spelling
        # of that name is the landmine that broke the installer.
        self.assertIsNone(
            re.search(r"\$upstream\b", _installer_code(), re.IGNORECASE),
            "install.ps1 reintroduced $Upstream/$upstream. PowerShell variable "
            "names are case-insensitive, so the base URL and the API key collide "
            "and the key ends up in base_url",
        )

    def test_launchers_are_generated_from_placeholders(self):
        # Values are filled in with a literal .Replace() into single-quoted
        # here-strings, so nothing can expand into the wrong slot.
        text = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("__BASE_URL__", text)
        self.assertIn("__KEY_FILE__", text)

    def test_both_saved_keys_get_user_restricted_windows_acls(self):
        text = (ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("function Protect-UserFile($Path)", text)
        self.assertIn("$acl.SetAccessRuleProtection($true, $false)", text)
        self.assertIn("Protect-UserFile $KeyFile", text)
        self.assertIn("Protect-UserFile $AstraKeyFile", text)

    def test_launcher_loads_catalog_without_shared_daemon(self):
        self.assertIn("xingchi-codex-runner.py", _installer_code())
        self.assertIn("%XINGCHI_RUNNER%", _installer_code())

    def test_installer_refreshes_every_inherit_helper(self):
        code = _installer_code()
        for name in ("xingchi_history.py", "xingchi_tui.py", "xingchi_conpty.py", "xingchi_auto.py", "xingchi_appserver.py"):
            self.assertIn(f"Copy-Item (Join-Path $SelfDir 'bin\\{name}') "
                          f"(Join-Path $Bin '{name}') -Force", code)
        self.assertIn("$RuntimeBin = Join-Path $XDir 'bin'", code)
        self.assertIn('Copy-Item (Join-Path $Bin $runtime) (Join-Path $RuntimeBin $runtime) -Force', code)
        for name in ('xingchi-codex.cmd', 'xingchi.cmd', 'xingchi-codex-runner.py',
                     'xingchi_history.py', 'xingchi_tui.py', 'xingchi_conpty.py', 'xingchi_auto.py', 'xingchi_appserver.py'):
            self.assertIn("'" + name + "'", code)


@unittest.skipUnless(POWERSHELL, "PowerShell is not installed")
class PowerShellModuleTests(unittest.TestCase):
    def test_installer_prefers_running_hosts_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            module_root = home / "foreign-modules"
            module = module_root / "Microsoft.PowerShell.Security"
            module.mkdir(parents=True)
            (module / "Microsoft.PowerShell.Security.psd1").write_text(
                "@{ ModuleVersion = '99.0'; PowerShellVersion = '99.0'; "
                "RootModule = 'ForeignSecurity.psm1' }\n",
                encoding="utf-8",
            )
            (module / "ForeignSecurity.psm1").write_text(
                "throw 'An incompatible security module was loaded'\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [POWERSHELL, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                 "$ErrorActionPreference='Stop'; "
                 "Remove-Module Microsoft.PowerShell.Security -ErrorAction SilentlyContinue; "
                 "$env:PSModulePath=$env:XINGCHI_TEST_MODULE_ROOT+"
                 "[IO.Path]::PathSeparator+[IO.Path]::Combine($PSHOME,'Modules'); "
                 ". $env:XINGCHI_TEST_INSTALLER -Help; "
                 "Import-Module Microsoft.PowerShell.Security; "
                 "$module=Get-Module Microsoft.PowerShell.Security; "
                 "if (-not $module.ModuleBase.StartsWith($PSHOME)) { "
                 "throw 'Security module came from another PowerShell installation' }; "
                 "Write-Output 'HOST_MODULE_OK'"],
                env={**os.environ, "USERPROFILE": str(home),
                     "LOCALAPPDATA": str(home),
                     "XINGCHI_TEST_MODULE_ROOT": str(module_root),
                     "XINGCHI_TEST_INSTALLER": str(ROOT / "install.ps1")},
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("HOST_MODULE_OK", result.stdout)


@unittest.skipUnless(POWERSHELL, "PowerShell is not installed")
class PowerShellBootstrapTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="xingchi-bootstrap-")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.fake_bin = self.home / "process bin"
        self.fake_bin.mkdir()
        self.prefix = self.home / "custom npm prefix"
        self.env = {
            **os.environ,
            "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home / "localappdata"),
            "APPDATA": str(self.home / "appdata"),
            "PATH": str(self.fake_bin),
            "XINGCHI_TEST_INSTALLER": str(ROOT / "install.ps1"),
            "XINGCHI_TEST_PYTHON": sys.executable,
            "XINGCHI_TEST_PREFIX": str(self.prefix),
            "XINGCHI_TEST_PROCESS_BIN": str(self.fake_bin),
        }

    def powershell(self, code):
        return subprocess.run(
            [POWERSHELL, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", code],
            env=self.env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30,
        )

    def test_downloaded_header_executes_as_text_without_breaking_param(self):
        result = self.powershell(
            "$ErrorActionPreference='Stop'; "
            "$source=[Text.Encoding]::UTF8.GetString([IO.File]::ReadAllBytes($env:XINGCHI_TEST_INSTALLER)); "
            "$header=$source.Substring(0,$source.IndexOf('$ErrorActionPreference')); "
            "Invoke-Expression ($header + \"Write-Output 'PARAM_OK'\");"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PARAM_OK", result.stdout)

    def test_file_execution_preserves_both_group_labels(self):
        result = self.powershell(
            "$ErrorActionPreference='Stop'; "
            "[Console]::OutputEncoding=New-Object Text.UTF8Encoding($false); "
            ". $env:XINGCHI_TEST_INSTALLER -Help"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GPT公益/Sol", result.stdout)
        self.assertIn("Astra-专属余额", result.stdout)

    def fake_codex(self, path, version):
        if os.name == "nt":
            path.with_suffix(".cmd").write_text(f"@echo off\necho codex-cli {version}\n")
        else:
            path.write_text(f"#!/bin/sh\nprintf 'codex-cli {version}\\n'\n")
            path.chmod(0o755)

    def npm_fixture(self):
        fixture = self.fake_bin / "npm-fixture.py"
        fixture.write_text(textwrap.dedent("""\
            import os, pathlib, sys
            prefix = pathlib.Path(os.environ['XINGCHI_TEST_PREFIX'])
            if sys.argv[1:] == ['prefix', '-g']:
                print(prefix)
            elif sys.argv[1:] == ['install', '-g', '@openai/codex']:
                prefix.mkdir(parents=True, exist_ok=True)
                (prefix / 'codex.cmd').write_text('@echo off\\necho codex-cli 0.173.0\\n')
                if os.name != 'nt':
                    cli = prefix / 'codex'
                    cli.write_text("#!/bin/sh\\nprintf 'codex-cli 0.173.0\\\\n'\\n")
                    cli.chmod(0o755)
            else:
                raise SystemExit('Unexpected npm invocation: ' + repr(sys.argv[1:]))
            """), encoding="utf-8")
        if os.name == "nt":
            (self.fake_bin / "npm.cmd").write_text(
                f'@echo off\n"{sys.executable}" "{fixture}" %*\nexit /b %ERRORLEVEL%\n'
            )
        else:
            npm = self.fake_bin / "npm"
            npm.write_text(f'#!{sys.executable}\nexec(compile(open({str(fixture)!r}).read(), {str(fixture)!r}, "exec"))\n')
            npm.chmod(0o755)

    def check_cli_install(self):
        self.npm_fixture()
        # Execute the actual CLI stage with real isolated native npm/Codex
        # fixtures. The key, network, ACL and integration stages never run.
        result = self.powershell(
            "$ErrorActionPreference='Stop'; "
            "$source=[IO.File]::ReadAllText($env:XINGCHI_TEST_INSTALLER); "
            "$tokens=$null; $errors=$null; "
            "$ast=[Management.Automation.Language.Parser]::ParseInput($source,[ref]$tokens,[ref]$errors); "
            "if ($errors.Count) { throw $errors[0] }; "
            "$functions=$ast.FindAll({param($node) $node -is "
            "[Management.Automation.Language.FunctionDefinitionAst]},$false); "
            "foreach ($function in $functions) { . ([scriptblock]::Create($function.Extent.Text)) }; "
            "$python=$env:XINGCHI_TEST_PYTHON; $SelfDir=Split-Path $env:XINGCHI_TEST_INSTALLER; "
            "$start=$source.IndexOf('Write-Host \"`n[2/3] Codex CLI\"'); "
            "$end=$source.IndexOf('Write-Host \"`n[3/3]'); "
            ". ([scriptblock]::Create($source.Substring($start,$end-$start))); "
            "$actual=Get-Command codex -CommandType Application | Select-Object -First 1; "
            "if ((Split-Path $actual.Source) -ne $env:XINGCHI_TEST_PREFIX) { throw 'Wrong Codex selected' }; "
            "if ($env:PATH.Split([IO.Path]::PathSeparator) -notcontains $env:XINGCHI_TEST_PROCESS_BIN) { "
            "throw 'Process PATH was lost' }; Write-Output 'CODEX_OK'"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CODEX_OK", result.stdout)

    def test_npm_install_finds_custom_prefix_and_preserves_process_path(self):
        self.check_cli_install()

    def test_npm_update_selects_new_cli_over_an_older_path_copy(self):
        # CI also installs a compatible reference CLI later on PATH. Keep an
        # outdated fixture first so it cannot bypass this test's npm update.
        host_bin = self.home / "host CLI"
        host_bin.mkdir()
        self.fake_codex(host_bin / "codex", "0.173.0")
        self.env["PATH"] += os.pathsep + str(host_bin)
        self.fake_codex(self.fake_bin / "codex", "0.172.0")
        self.check_cli_install()


@unittest.skipUnless(os.name == "nt", "the Windows installer only runs on Windows")
@unittest.skipUnless(POWERSHELL, "PowerShell is not installed")
class WindowsInstallTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name)
        for name in (".codex", "appdata", "localappdata"):
            (self.home / name).mkdir()

        self.server = HTTPServer(("127.0.0.1", 0), _ModelsHandler)
        self.server.requests = []
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base_url = "http://127.0.0.1:%d/v1" % self.server.server_address[1]

        # A stub keeps this test offline: without it the installer would run
        # "npm install -g @openai/codex" against the real npm prefix.
        fake_bin = self.home / "fakebin"
        fake_bin.mkdir()
        (fake_bin / "codex.cmd").write_text(
            '@echo off\nif "%~1"=="--version" (\n'
            '  if defined XINGCHI_TEST_CODEX_WARNING echo benign test warning 1>&2\n'
            '  echo codex-cli 0.173.0\n  exit /b 0\n)\n'
            'echo %*>"%XINGCHI_TEST_ARGS%"\n'
            'echo %XINGCHI_API_KEY%>"%XINGCHI_TEST_KEY%"\nexit /b 3\n'
        )
        # Fail closed if version detection regresses: never invoke the real
        # package manager, even when an installer incorrectly attempts an update.
        for name in ("npm", "winget"):
            (fake_bin / (name + ".cmd")).write_text(
                '@echo off\necho %*>"%XINGCHI_TEST_FORBIDDEN_INSTALL%"\n'
                'echo Unexpected package installation in isolated test 1>&2\nexit /b 91\n'
            )

        self.env = dict(os.environ)
        self.env.update(
            {
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "APPDATA": str(self.home / "appdata"),
                "LOCALAPPDATA": str(self.home / "localappdata"),
                "CODEX_HOME": str(self.home / ".codex"),
                "XINGCHI_HOME": str(self.home / ".xingchi"),
                "XINGCHI_BIN": str(self.home / "bin"),
                # Padded on purpose: the installer trims pasted keys.
                "XINGCHI_API_KEY": "  " + KEY + "  ",
                "XINGCHI_ASTRA_API_KEY": "  " + ASTRA_KEY + "  ",
                "XINGCHI_UPSTREAM": self.base_url,
                # Never touch the developer's real PATH from a test.
                "XINGCHI_NO_PATH": "1",
                "XINGCHI_SKIP_INTEGRATIONS": "1",
                "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                "XINGCHI_TEST_ARGS": str(self.home / "args.txt"),
                "XINGCHI_TEST_KEY": str(self.home / "selected-key.txt"),
                "XINGCHI_TEST_FORBIDDEN_INSTALL": str(self.home / "forbidden-install.txt"),
            }
        )
        for name in ("XINGCHI_CODEX_BIN", "XINGCHI_INHERIT_EVENTS", "XINGCHI_TEST_CODEX_WARNING"):
            self.env.pop(name, None)
        self._result = None

    def install(self):
        if self._result is None:
            self._result = subprocess.run(
                [
                    POWERSHELL,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ROOT / "install.ps1"),
                    "-Yes",
                ],
                env=self.env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
        self.assertEqual(
            self._result.returncode,
            0,
            "installer failed\nstdout:\n%s\nstderr:\n%s"
            % (self._result.stdout, self._result.stderr),
        )
        self.assertFalse((self.home / "forbidden-install.txt").exists(),
                         "installer attempted a package-manager update")
        return self._result

    def test_key_never_lands_in_base_url(self):
        path_before = _user_path()
        self.install()
        self.assertEqual(
            path_before, _user_path(), "-NoPath must not rewrite the user PATH"
        )

        config = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn('base_url = "%s"' % self.base_url, config)
        self.assertIn('env_key = "XINGCHI_API_KEY"', config)
        self.assertNotIn(KEY, config)

        # The specific failure that shipped: the key used as the base URL.
        for line in config.splitlines():
            if line.strip().startswith(("base_url", "model_catalog_url")):
                self.assertNotIn(KEY, line, "API key reached a URL: %s" % line)

        # The key belongs on the wire as a bearer header, not in the request
        # target (a key-as-URL produces a request for "<key>/models").
        self.assertEqual(
            [request["authorization"] for request in self.server.requests],
            ["Bearer " + KEY, "Bearer " + ASTRA_KEY],
        )
        self.assertTrue(all(request["path"] == "/v1/models" for request in self.server.requests))

        # The padded key was trimmed before it reached disk.
        key_file = (self.home / ".xingchi" / "upstream.key").read_text(encoding="utf-8")
        self.assertEqual(key_file, KEY + "\n")
        astra_file = (self.home / ".xingchi" / "astra.key").read_text(encoding="utf-8")
        self.assertEqual(astra_file, ASTRA_KEY + "\n")

    def test_installs_reasoning_catalog_with_all_levels(self):
        self.install()
        codex_home = self.home / ".codex"
        config = (codex_home / "config.toml").read_text(encoding="utf-8")
        catalog_path = codex_home / "xingchi-models.json"
        self.assertIn("model_catalog_json = " + json.dumps(str(catalog_path), ensure_ascii=False), config)
        self.assertNotIn("model_reasoning_effort", config)
        settings = tomllib.loads(config)
        self.assertEqual(settings["sandbox_mode"], "danger-full-access")
        self.assertEqual(settings["approval_policy"], "never")
        self.assertNotIn("XingchiAstra", settings["model_providers"])
        self.assertEqual(settings["model_providers"]["OpenAI"]["capabilities"]["remote_compaction"], "unsupported")
        self.assertEqual(settings["features"], {
            "api_key_model_discovery": True, "image_generation": True, "goals": True,
        })
        models = json.loads(catalog_path.read_text(encoding="utf-8"))["models"]
        self.assertEqual([model["slug"] for model in models], ["gpt-6.1-sol"])
        astra_catalog = json.loads((codex_home / "xingchi-models-astra.json").read_text(encoding="utf-8"))["models"]
        self.assertEqual([model["slug"] for model in astra_catalog], [
            *json.loads((ROOT / "lib/model-groups.json").read_text(encoding="utf-8"))["astra"],
        ])
        astra_reasoning = next(model for model in astra_catalog if model["slug"] == "gpt-6-astra")
        self.assertEqual(
            [level["effort"] for level in astra_reasoning["supported_reasoning_levels"]],
            ["low", "medium", "high", "xhigh", "max", "ultra"],
        )
        self.assertEqual(
            [level["effort"] for level in models[0]["supported_reasoning_levels"]],
            ["low", "medium", "high", "xhigh", "max", "ultra"],
        )

    def test_launchers_do_not_contain_the_key(self):
        target = self.home / "bin"
        target.mkdir()
        payloads = ("xingchi-codex-runner.py", "xingchi_history.py", "xingchi_tui.py",
                    "xingchi_conpty.py", "xingchi_auto.py", "xingchi_appserver.py")
        for name in payloads:
            (target / name).write_text("# stale installation\n")
        self.install()

        launcher = (self.home / "bin" / "xingchi-codex.cmd").read_text(encoding="utf-8")
        status = (self.home / "bin" / "xingchi.cmd").read_text(encoding="utf-8")
        runner = (self.home / "bin" / "xingchi-codex-runner.py").read_text(encoding="utf-8")
        for name in payloads:
            self.assertEqual((target / name).read_bytes(), (ROOT / "bin" / name).read_bytes(),
                             f"The installer left an outdated {name}")
        for name in (*payloads, 'xingchi-codex.cmd', 'xingchi.cmd'):
            self.assertEqual((self.home / '.xingchi/bin' / name).read_bytes(), (target / name).read_bytes(),
                             f"The Xingchi runtime copy left an outdated {name}")

        self.assertIn('set "XINGCHI_UPSTREAM=%s"' % self.base_url, launcher)
        self.assertIn("upstream.key", runner)
        self.assertIn("astra.key", runner)
        self.assertIn("XINGCHI_RUNNER", launcher)
        self.assertIn("xingchi-codex-runner.py", launcher)
        self.assertIn(self.base_url, status)

        for name, text in (("xingchi-codex.cmd", launcher), ("xingchi.cmd", status),
                           ("xingchi-codex-runner.py", runner)):
            self.assertNotIn(KEY, text, "the API key leaked into %s" % name)
            self.assertNotIn(ASTRA_KEY, text, "the Astra key leaked into %s" % name)

    def test_installed_runtimes_register_automatic_recovery_hooks(self):
        self.install()
        for directory in (self.home / "bin", self.home / ".xingchi/bin"):
            with self.subTest(runtime=directory):
                result = _installed_interactive_launch(
                    directory / "xingchi-codex-runner.py", self.home, self.env,
                )
                self.assertEqual(result["status"], 0)
                self.assertTrue(result["automatic"])
                self.assertIn("--enable", result["command"])
                self.assertIn("hooks", result["command"])
                self.assertIn("--dangerously-bypass-hook-trust", result["command"])
                self.assertEqual(set(result["hooks"]), AUTOMATIC_HOOKS)
                for handlers in result["hooks"].values():
                    hook = handlers[-1]["hooks"][0]
                    _assert_hook_runner(self, hook["commandWindows"],
                                        directory / "xingchi-codex-runner.py")
                    self.assertIn("--inherit-event", hook["command"])
                self.assertEqual({event["event"] for event in result["events"]}, AUTOMATIC_HOOKS)
                failure = next(event for event in result["events"] if event["event"] == "PostModelRequest")
                self.assertEqual(failure["limit"], "session_turn_limit_exceeded")

    def test_benign_cli_version_warning_does_not_trigger_npm_update(self):
        self.env["XINGCHI_TEST_CODEX_WARNING"] = "1"
        self.install()
        self.assertFalse((self.home / "forbidden-install.txt").exists())
        self.assertIn("Installation complete", self._result.stdout)

    def test_custom_npm_prefix_works_after_install_and_in_a_fresh_terminal(self):
        prefix = self.home / "custom npm prefix"
        prefix.mkdir()
        (self.home / "fakebin/codex.cmd").replace(prefix / "codex.cmd")
        # Without this outdated stub, CI's compatible reference Codex remains
        # on PATH, skips npm entirely, and gets pinned instead of our fixture.
        (self.home / "fakebin/codex.cmd").write_text(
            '@echo off\nif "%~1"=="--version" (\n'
            '  echo codex-cli 0.172.0\n  exit /b 0\n)\n'
            'echo Unexpected launch of outdated Codex fixture 1>&2\nexit /b 92\n'
        )
        installed = self.home / "npm-install.txt"
        (self.home / "fakebin/npm.cmd").write_text(
            '@echo off\nif "%~1"=="prefix" (\n'
            f'  echo {prefix}\n  exit /b 0\n)\n'
            'if "%~1 %~2 %~3"=="install -g @openai/codex" (\n'
            f'  echo installed>"{installed}"\n  exit /b 0\n)\n'
            'exit /b 91\n'
        )
        path_before = _user_path()
        self.install()
        self.assertTrue(installed.is_file(), "the fixture npm update must run")
        self.assertEqual(path_before, _user_path(), "-NoPath must preserve the user PATH")
        launcher = self.home / "bin/xingchi-codex.cmd"
        selected = re.search(r'^if not defined XINGCHI_CODEX_BIN set "XINGCHI_CODEX_BIN=([^"\r\n]+)"$',
                             launcher.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertIsNotNone(selected, "the launcher must pin its selected CLI")
        self.assertEqual(Path(selected[1]).resolve(strict=True),
                         (prefix / "codex.cmd").resolve(strict=True))
        # npm's custom directory is absent from both this process's original
        # PATH and the registry. The generated launcher must remember the CLI.
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", str(launcher), "--search"],
            env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual((self.home / "selected-key.txt").read_text().strip(), KEY)

    def test_launcher_forwards_model_effort_and_exit_code(self):
        self.install()
        launcher = self.home / "bin/xingchi-codex.cmd"
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", str(launcher), "-m", "gpt-6-luna",
             "-c", "model_reasoning_effort=max", "-a", "on-request", "-s",
             "read-only", "--approve-for-me", "--search"],
            env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        forwarded = (self.home / "args.txt").read_text().strip()
        self.assertEqual(
            forwarded,
            "--no-daemon -m gpt-6-luna -c model_reasoning_effort=max "
            "-a on-request -s read-only --approve-for-me --search",
        )
        self.assertEqual((self.home / "selected-key.txt").read_text().strip(), KEY)

    def test_launcher_astra_flag_selects_astra_key_and_default_model(self):
        self.install()
        launcher = self.home / "bin" / "xingchi-codex.cmd"
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", str(launcher), "--astra", "--search"],
            env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        forwarded = (self.home / "args.txt").read_text().strip()
        self.assertIn("model_catalog_json", forwarded)
        self.assertIn("xingchi-models-astra.json", forwarded)
        self.assertIn("-m gpt-6-astra", forwarded)
        self.assertIn("--search", forwarded)
        self.assertEqual((self.home / "selected-key.txt").read_text().strip(), ASTRA_KEY)

    def test_continue_forks_with_the_selected_key(self):
        self.install()
        launcher = self.home / "bin" / "xingchi-codex.cmd"
        for flags, key in (([], KEY), (["--astra"], ASTRA_KEY)):
            with self.subTest(flags=flags):
                result = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(launcher), *flags, "--continue", "--search"],
                    env=self.env, capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                forwarded = (self.home / "args.txt").read_text().strip()
                self.assertIn("fork --last --search", forwarded)
                self.assertNotIn("--continue", forwarded)
                self.assertNotIn("-m ", forwarded, "Fork must preserve the previous model")
                self.assertEqual((self.home / "selected-key.txt").read_text().strip(), key)

    def test_reinstall_preserves_model_and_effort(self):
        self.install()
        path = self.home / ".codex/config.toml"
        (self.home / ".xingchi/models.txt").write_text("sol:gpt-6.1-terra\n", encoding="utf-8")
        text = path.read_text(encoding="utf-8").replace('model = "gpt-6.1-sol"', 'model = "gpt-6.1-terra"')
        path.write_text('model_reasoning_effort = "ultra"\n' + text, encoding="utf-8")
        self._result = None
        self.install()
        settings = tomllib.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(settings["model"], "gpt-6.1-terra")
        self.assertEqual(settings["model_reasoning_effort"], "ultra")
        self.assertEqual(settings["model_providers"]["OpenAI"]["capabilities"]["remote_compaction"], "unsupported")

    def test_incompatible_inherited_security_module_does_not_break_key_acls(self):
        # Reproduce pwsh -> Python -> powershell.exe with an incompatible
        # Microsoft.PowerShell.Security ahead of the host's bundled modules.
        module_root = self.home / "foreign-modules"
        module = module_root / "Microsoft.PowerShell.Security"
        module.mkdir(parents=True)
        (module / "Microsoft.PowerShell.Security.psd1").write_text(
            "@{ ModuleVersion = '99.0'; PowerShellVersion = '99.0'; "
            "RootModule = 'ForeignSecurity.psm1'; "
            "FunctionsToExport = @('Set-Acl', 'Get-Acl') }\n",
            encoding="utf-8",
        )
        (module / "ForeignSecurity.psm1").write_text(
            "throw 'An incompatible security module was loaded'\n",
            encoding="utf-8",
        )
        self.env["PSModulePath"] = str(module_root) + os.pathsep + self.env.get("PSModulePath", "")
        self.install()

        # Read the actual ACLs after setup; protection must never be skipped
        # merely to make installation succeed.
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-Command",
             "$ErrorActionPreference='Stop'; "
             "Import-Module ([IO.Path]::Combine($PSHOME, 'Modules', "
             "'Microsoft.PowerShell.Security', 'Microsoft.PowerShell.Security.psd1')); "
             "$paths=@('upstream.key','astra.key'); foreach ($name in $paths) { "
             "$acl=Get-Acl -LiteralPath ([IO.Path]::Combine($env:XINGCHI_HOME,$name)); "
             "if (-not $acl.AreAccessRulesProtected) { throw 'ACL inheritance enabled' }; "
             "$allowed=@([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, "
             "'S-1-5-18', 'S-1-5-32-544'); "
             "foreach ($rule in $acl.Access) { "
             "$sid=$rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value; "
             "if ($sid -notin $allowed) { throw 'Unexpected ACL principal' } "
             "}; Write-Output $name }"],
            env=self.env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["upstream.key", "astra.key"])


if __name__ == "__main__":
    unittest.main()
