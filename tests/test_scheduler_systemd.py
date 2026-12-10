# SPDX-License-Identifier: MIT
"""P3 systemd adapter writes only its owned private user unit."""
import stat
import subprocess
import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from scripts.operations.protection import scheduler_systemd


class SchedulerSystemdTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.paths = {
            "policy_directory": self.home / "policies",
            "history_directory": self.home / "history",
            "profile_directory": self.home / "profiles",
            "artifact_directory": self.home / "artifacts",
            "schedule_directory": self.home / "schedules",
        }

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def ok(*, stdout=""):
        return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    def runner(self, calls, *, start_ok=True, start_active=False):
        active = [start_active]
        def run(argv, **_kwargs):
            calls.append(tuple(argv))
            if argv[0] == "loginctl":
                return self.ok(stdout="yes\n")
            if argv[0] == "systemctl" and argv[2] == "is-active":
                return self.ok() if active[0] else subprocess.CompletedProcess(argv, 3)
            if (argv[0] == "systemctl" and argv[2] == "restart"
                    and start_ok):
                active[0] = True
            if (argv[0] == "systemctl" and argv[2] == "enable"
                    and "--now" in argv and start_ok):
                active[0] = True
            return self.ok()
        return run

    def test_unit_quotes_explicit_shared_runtime_paths_without_secret_values(self):
        paths = {key: value / "has space" for key, value in self.paths.items()}
        rendered = scheduler_systemd.render_unit(paths, python="/usr/bin/python3",
                                                 module_root=self.home / "repo root")
        self.assertIn("# Atlas KubeKit managed backup scheduler", rendered)
        self.assertIn("Type=simple", rendered)
        self.assertIn("Restart=on-failure", rendered)
        self.assertIn("TimeoutStopSec=2h 15min", rendered)
        self.assertIn("--policy-dir", rendered)
        self.assertIn("\x20", rendered)
        self.assertNotIn("credential", rendered.lower())
        self.assertNotIn("password", rendered.lower())

    def test_unit_defaults_working_directory_to_repository_root(self):
        rendered = scheduler_systemd.render_unit(self.paths, python="/usr/bin/python3")
        expected = str(Path(scheduler_systemd.__file__).resolve().parents[3])
        self.assertIn("WorkingDirectory=" + expected, rendered)

    def test_install_enables_linger_and_starts_owned_service(self):
        calls = []
        with patch.object(scheduler_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            result = scheduler_systemd.install(self.paths, home=self.home,
                python="/usr/bin/python3", module_root=self.home / "repo",
                runner=self.runner(calls))
        unit = Path(result["unit"])
        self.assertTrue(result["active"])
        self.assertEqual(stat.S_IMODE(unit.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(unit.stat().st_mode), 0o600)
        self.assertIn(("systemctl", "--user", "enable", "--now", scheduler_systemd._UNIT), calls)
        self.assertIn(("loginctl", "show-user", scheduler_systemd.pwd.getpwuid(os.geteuid()).pw_name,
                       "--property=Linger", "--value"), calls)

    def test_update_restarts_an_already_active_service(self):
        calls = []
        directory = self.home / ".config/systemd/user"
        directory.mkdir(parents=True, mode=0o700)
        unit = directory / scheduler_systemd._UNIT
        unit.write_text("# Atlas KubeKit managed backup scheduler\nold\n")
        unit.chmod(0o600)
        with patch.object(scheduler_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            scheduler_systemd.install(self.paths, home=self.home,
                runner=self.runner(calls, start_ok=True, start_active=True))
        self.assertIn(("systemctl", "--user", "restart", scheduler_systemd._UNIT), calls)
        self.assertIn(("systemctl", "--user", "enable", scheduler_systemd._UNIT), calls)

    def test_install_refuses_foreign_unit_and_does_not_overwrite_it(self):
        directory = self.home / ".config/systemd/user"
        directory.mkdir(parents=True, mode=0o700)
        unit = directory / scheduler_systemd._UNIT
        unit.write_text("[Service]\nExecStart=/foreign/service\n")
        unit.chmod(0o600)
        calls = []
        with patch.object(scheduler_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(ValueError, "foreign scheduler unit"):
                scheduler_systemd.install(self.paths, home=self.home, runner=self.runner(calls))
        self.assertEqual(unit.read_text(), "[Service]\nExecStart=/foreign/service\n")
        self.assertFalse(any(call[:3] == ("systemctl", "--user", "enable") for call in calls))

    def test_failed_start_restores_previous_managed_unit(self):
        directory = self.home / ".config/systemd/user"
        directory.mkdir(parents=True, mode=0o700)
        unit = directory / scheduler_systemd._UNIT
        previous = "# Atlas KubeKit managed backup scheduler\nold\n"
        unit.write_text(previous)
        unit.chmod(0o600)
        calls = []
        runner = self.runner(calls, start_ok=False)
        with patch.object(scheduler_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(ValueError, "did not become active"):
                scheduler_systemd.install(self.paths, home=self.home, runner=runner)
        self.assertEqual(unit.read_text(), previous)

    def test_failed_active_update_restarts_previous_unit_even_if_not_enabled(self):
        directory = self.home / ".config/systemd/user"
        directory.mkdir(parents=True, mode=0o700)
        unit = directory / scheduler_systemd._UNIT
        previous = "# Atlas KubeKit managed backup scheduler\nold\n"
        unit.write_text(previous)
        unit.chmod(0o600)
        active = [True]
        restart_attempts = [0]
        calls = []

        def runner(argv, **_kwargs):
            calls.append(tuple(argv))
            if argv[0] == "loginctl":
                return self.ok(stdout="yes\n")
            if argv[0] == "systemctl" and argv[2] == "is-enabled":
                return subprocess.CompletedProcess(argv, 1)
            if argv[0] == "systemctl" and argv[2] == "is-active":
                return self.ok() if active[0] else subprocess.CompletedProcess(argv, 3)
            if argv[0] == "systemctl" and argv[2] == "restart":
                restart_attempts[0] += 1
                active[0] = restart_attempts[0] > 1
                return self.ok() if active[0] else subprocess.CompletedProcess(argv, 1)
            return self.ok()

        with patch.object(scheduler_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(ValueError, "could not start"):
                scheduler_systemd.install(self.paths, home=self.home, runner=runner)
        self.assertEqual(unit.read_text(), previous)
        self.assertEqual(restart_attempts[0], 2)

    def test_remove_requires_owned_file_and_deletes_only_unit(self):
        directory = self.home / ".config/systemd/user"
        directory.mkdir(parents=True, mode=0o700)
        unit = directory / scheduler_systemd._UNIT
        unit.write_text("# Atlas KubeKit managed backup scheduler\n")
        unit.chmod(0o600)
        calls = []
        with patch.object(scheduler_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            result = scheduler_systemd.remove(home=self.home, runner=self.runner(calls))
        self.assertEqual(result["unit"], str(unit))
        self.assertFalse(unit.exists())
        self.assertTrue(directory.exists())
        self.assertIn(("systemctl", "--user", "disable", "--now", scheduler_systemd._UNIT), calls)

    def test_remove_preserves_unit_when_systemd_cannot_stop_it(self):
        directory = self.home / ".config/systemd/user"
        directory.mkdir(parents=True, mode=0o700)
        unit = directory / scheduler_systemd._UNIT
        unit.write_text("# Atlas KubeKit managed backup scheduler\n")
        unit.chmod(0o600)

        def runner(argv, **_kwargs):
            if argv[0] == "systemctl" and argv[2] == "disable":
                return subprocess.CompletedProcess(argv, 1)
            return self.ok()

        with patch.object(scheduler_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(ValueError, "could not stop"):
                scheduler_systemd.remove(home=self.home, runner=runner)
        self.assertTrue(unit.exists())


if __name__ == "__main__":
    unittest.main()
