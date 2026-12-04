import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("setup_openbot", ROOT / "scripts/setup-openbot.py")
setup_openbot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup_openbot)


@unittest.skipUnless(os.name == "posix", "Linux shell launchers")
class OpenBotSetupTests(unittest.TestCase):
    def fixture(self, root):
        home = root / "home with space"
        (home / ".agents/skills").mkdir(parents=True)
        template = root / "openbot.desktop"
        template.write_text("[Desktop Entry]\nName=OpenBot\nExec=openbot %U\nIcon=openbot\nType=Application\n")
        application = root / "application"
        application.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            "print(json.dumps({'provider': os.getenv('OPENBOT_CODEX_PATH'), 'args': sys.argv[1:]}))\n"
        )
        application.chmod(0o755)
        xingchi = root / "xingchi"
        xingchi.write_text("#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        xingchi.chmod(0o755)
        return home, application, xingchi, template

    def test_installs_working_launchers_without_mutating_shared_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            paths = setup_openbot.setup(home, app, xingchi, template, False)
            self.assertEqual(len(paths), 4)
            self.assertFalse((home / ".local").exists())
            self.assertEqual(paths, setup_openbot.setup(home, app, xingchi, template, True))
            launch = subprocess.run([str(home / ".local/bin/openbot"), "openbot://test"], capture_output=True, text=True, check=True)
            output = json.loads(launch.stdout)
            self.assertEqual(output["args"], ["openbot://test"])
            provider = Path(output["provider"])
            result = subprocess.run([str(provider), "app-server", "--listen", "stdio://"], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout), [
                "-c", 'model="gpt-6.1-sol"', "-c", 'sandbox_mode="danger-full-access"',
                "-c", 'approval_policy="never"', "app-server", "--listen", "stdio://",
            ])
            self.assertEqual(setup_openbot.setup(home, app, xingchi, template, True), [])
            self.assertEqual(list((home / ".agents/skills").iterdir()), [])
            self.assertFalse((home / ".codex").exists())

    def test_preserves_custom_desktop_fields_and_original_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            desktop = home / ".local/share/applications/openbot.desktop"
            desktop.parent.mkdir(parents=True)
            original = template.read_text() + "Comment=My settings\n[Desktop Action Logs]\nExec=openbot-logs\n"
            desktop.write_text(original)
            setup_openbot.setup(home, app, xingchi, template, True)
            self.assertIn("Comment=My settings", desktop.read_text())
            self.assertIn("[Desktop Action Logs]\nExec=openbot-logs", desktop.read_text())
            self.assertEqual(desktop.with_name("openbot.desktop.xingchi.bak").read_text(), original)

    def test_existing_login_autostart_uses_wrapper_with_a_clean_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            autostart = home / ".config/autostart/openbot.desktop"
            autostart.parent.mkdir(parents=True)
            original = ("[Desktop Entry]\nType=Application\nName=OpenBot\n"
                        f'Exec="{app}"\nTryExec={app}\nTerminal=false\n'
                        "X-GNOME-Autostart-enabled=true\nX-GNOME-Autostart-Delay=5\n")
            autostart.write_text(original)
            self.assertIn(autostart, setup_openbot.setup(home, app, xingchi, template, False))
            self.assertEqual(autostart.read_text(), original, "preview must not change login startup")
            setup_openbot.setup(home, app, xingchi, template, True)
            updated = autostart.read_text()
            self.assertIn("X-GNOME-Autostart-enabled=true\nX-GNOME-Autostart-Delay=5", updated)
            self.assertIn(f"TryExec={home / '.local/bin/openbot'}", updated)
            command = next(line[5:] for line in updated.splitlines() if line.startswith("Exec="))
            launch = subprocess.run([arg for arg in shlex.split(command) if arg != "%U"],
                                    env={"HOME": str(home), "PATH": os.environ["PATH"]},
                                    capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(launch.stdout)["provider"],
                             str(home / ".local/bin/xingchi-openbot-codex"))
            self.assertEqual(autostart.with_name("openbot.desktop.xingchi.bak").read_text(), original)
            self.assertEqual(setup_openbot.setup(home, app, xingchi, template, True), [])

    def test_login_autostart_is_not_enabled_when_absent_or_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            autostart = home / ".config/autostart/openbot.desktop"
            setup_openbot.setup(home, app, xingchi, template, True)
            self.assertFalse(autostart.exists())
            autostart.parent.mkdir(parents=True)
            autostart.write_text(template.read_text() + "Hidden=true\nX-GNOME-Autostart-enabled=false\n")
            setup_openbot.setup(home, app, xingchi, template, True)
            self.assertIn("Hidden=true\nX-GNOME-Autostart-enabled=false\n", autostart.read_text())

    def test_persists_provider_path_for_user_manager_login_startup(self):
        generator = Path("/usr/lib/systemd/user-environment-generators/30-systemd-environment-d-generator")
        if not generator.is_file():
            self.skipTest("systemd environment.d generator not installed")
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            home = home.rename(home.with_name('home with space $PATH "quoted"'))
            setup_openbot.setup(home, app, xingchi, template, True)
            result = subprocess.run([str(generator)],
                                    env={"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                                         "PATH": os.environ["PATH"]},
                                    capture_output=True, text=True, check=True)
            assignment = next(line for line in result.stdout.splitlines()
                              if line.startswith("OPENBOT_CODEX_PATH="))
            # The generator emits shell-escaped assignments. Simulate a direct
            # application launch after OpenBot refreshes its autostart entry.
            launch = subprocess.run(["sh", "-c", assignment + '\nexport OPENBOT_CODEX_PATH\nexec "$@"',
                                     "sh", str(app)], env={"PATH": os.environ["PATH"]},
                                    capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(launch.stdout)["provider"],
                             str(home / ".local/bin/xingchi-openbot-codex"))

    def test_refuses_unmanaged_login_environment_before_writing_launchers(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            environment = home / ".config/environment.d/60-xingchi-openbot.conf"
            environment.parent.mkdir(parents=True)
            environment.write_text("MY_CUSTOM_SETTING=keep\n")
            with self.assertRaisesRegex(ValueError, "unmanaged launcher"):
                setup_openbot.setup(home, app, xingchi, template, True)
            self.assertEqual(environment.read_text(), "MY_CUSTOM_SETTING=keep\n")
            self.assertFalse((home / ".local").exists())

    def test_refuses_autostart_symlink_before_installing_launchers(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            autostart = home / ".config/autostart/openbot.desktop"
            autostart.parent.mkdir(parents=True)
            autostart.symlink_to(template)
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                setup_openbot.setup(home, app, xingchi, template, True)
            self.assertFalse((home / ".local").exists())

    def test_refuses_unmanaged_wrapper_before_writing_other_files(self):
        with tempfile.TemporaryDirectory() as directory:
            home, app, xingchi, template = self.fixture(Path(directory))
            launcher = home / ".local/bin/openbot"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("my existing command")
            with self.assertRaisesRegex(ValueError, "unmanaged launcher"):
                setup_openbot.setup(home, app, xingchi, template, True)
            self.assertEqual(launcher.read_text(), "my existing command")
            self.assertFalse((launcher.parent / "xingchi-openbot-codex").exists())

    def test_desktop_command_escapes_reserved_characters(self):
        self.assertEqual(setup_openbot.desktop_command(Path('/home/a%/$b"/openbot')),
                         '"/home/a%%/\\\\$b\\\\"/openbot" %U')
