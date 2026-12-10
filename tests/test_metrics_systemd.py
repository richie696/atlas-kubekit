# SPDX-License-Identifier: MIT
"""M1 user-systemd service and credential lifecycle checks."""
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.protection import metrics_systemd


class MetricsSystemdTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.paths = {
            "policy_directory": self.home / "policies",
            "history_directory": self.home / "history",
            "profile_directory": self.home / "profiles",
        }

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def ok(*, stdout=""):
        return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    def runner(self, calls, *, active=False, start=True):
        state = [active]

        def run(argv, **_kwargs):
            calls.append(tuple(argv))
            if argv[0] == "loginctl":
                return self.ok(stdout="yes\n")
            if argv[0] == "systemctl" and argv[2] == "is-active":
                return self.ok() if state[0] else subprocess.CompletedProcess(argv, 3)
            if argv[0] == "systemctl" and argv[2] == "restart":
                state[0] = start
                return self.ok() if start else subprocess.CompletedProcess(argv, 1)
            if (argv[0] == "systemctl" and argv[2] == "enable"
                    and "--now" in argv):
                state[0] = start
                return self.ok() if start else subprocess.CompletedProcess(argv, 1)
            return self.ok()
        return run

    def test_unit_has_private_bind_and_credential_reference_but_no_token_value(self):
        token_path = self.home / ".local/state/atlas-kubekit/monitoring/prometheus-bearer-token"
        rendered = metrics_systemd.render_unit(
            self.paths, bind_address="10.20.1.20", port=9811,
            python="/usr/bin/python3", module_root=self.home / "repo root",
            token_path=token_path,
        )
        self.assertIn("--bind-address", rendered)
        self.assertIn('"10.20.1.20"', rendered)
        self.assertIn("LoadCredential=prometheus-bearer-token:", rendered)
        self.assertIn("Restart=on-failure", rendered)
        self.assertNotIn("token_urlsafe", rendered)
        self.assertIn("NoNewPrivileges=true", rendered)

    def test_public_listener_is_rejected_without_creating_state_or_unit(self):
        calls = []
        with patch.object(metrics_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(ValueError, "RFC1918"):
                metrics_systemd.install(self.paths, bind_address="0.0.0.0", home=self.home,
                                        runner=self.runner(calls))
        self.assertFalse((self.home / ".local").exists())
        self.assertEqual(calls, [])

    def test_install_generates_private_stable_token_and_starts_owned_service(self):
        calls = []
        with patch.object(metrics_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            result = metrics_systemd.install(
                self.paths, bind_address="10.20.1.20", home=self.home,
                python="/usr/bin/python3", module_root=self.home / "repo",
                runner=self.runner(calls),
            )
        unit = Path(result["unit"])
        token_file = Path(result["token_file"])
        token = token_file.read_text()
        self.assertTrue(result["active"])
        self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
        self.assertTrue(32 <= len(token) <= 256)
        self.assertNotIn(token, unit.read_text())
        self.assertEqual(stat.S_IMODE(unit.stat().st_mode), 0o600)
        self.assertTrue((token_file.parent.stat().st_mode & 0o777) == 0o700)
        self.assertIn(("systemctl", "--user", "enable", "--now",
                       metrics_systemd._UNIT), calls)
        with patch.object(metrics_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            second = metrics_systemd.install(
                self.paths, bind_address="10.20.1.20", home=self.home,
                python="/usr/bin/python3", module_root=self.home / "repo",
                runner=self.runner([], active=True),
            )
        self.assertEqual(Path(second["token_file"]).read_text(), token)

    def test_invalid_existing_token_is_preserved_and_fails_closed(self):
        directory = self.home / ".local/state/atlas-kubekit/monitoring"
        directory.mkdir(parents=True, mode=0o700)
        # pathlib creates intermediate directories using the process umask.
        for parent in (directory.parent, directory.parent.parent, self.home / ".local"):
            parent.chmod(0o700)
        token_file = directory / metrics_systemd._TOKEN_NAME
        token_file.write_text("invalid")
        token_file.chmod(0o600)
        calls = []
        with patch.object(metrics_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(ValueError, "credential is invalid"):
                metrics_systemd.install(self.paths, bind_address="10.20.1.20", home=self.home,
                                        runner=self.runner(calls))
        self.assertEqual(token_file.read_text(), "invalid")
        self.assertEqual(calls, [])

    def test_symlink_bearer_file_is_rejected(self):
        directory = self.home / ".local/state/atlas-kubekit/monitoring"
        directory.mkdir(parents=True, mode=0o700)
        external = self.home / "outside-token"
        external.write_text("b" * 48)
        external.chmod(0o600)
        token_file = directory / metrics_systemd._TOKEN_NAME
        token_file.symlink_to(external)
        with self.assertRaises(OSError):
            metrics_systemd._write_token(token_file)
        self.assertEqual(external.read_text(), "b" * 48)

    def test_foreign_unit_is_preserved_before_any_bearer_is_created(self):
        unit_directory = self.home / ".config/systemd/user"
        unit_directory.mkdir(parents=True, mode=0o700)
        unit = unit_directory / metrics_systemd._UNIT
        unit.write_text("[Service]\nExecStart=/unrelated\n")
        unit.chmod(0o600)
        calls = []
        with patch.object(metrics_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(ValueError, "foreign metrics systemd unit"):
                metrics_systemd.install(self.paths, bind_address="10.20.1.20", home=self.home,
                                        runner=self.runner(calls))
        self.assertEqual(unit.read_text(), "[Service]\nExecStart=/unrelated\n")
        self.assertFalse((self.home / ".local").exists())
        self.assertEqual(calls, [])

    def test_remove_deletes_only_owned_unit_and_keeps_bearer_for_secret_sync(self):
        calls = []
        with patch.object(metrics_systemd.shutil, "which", return_value="/usr/bin/systemctl"):
            result = metrics_systemd.install(self.paths, bind_address="10.20.1.20",
                                             home=self.home, runner=self.runner(calls))
            token_file = Path(result["token_file"])
            removed = metrics_systemd.remove(home=self.home,
                                              runner=self.runner(calls, active=True))
        self.assertFalse(Path(removed["unit"]).exists())
        self.assertTrue(token_file.exists())
        self.assertTrue(token_file.read_text())


if __name__ == "__main__":
    unittest.main()
