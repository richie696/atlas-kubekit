# SPDX-License-Identifier: MIT
"""The official 06 command uses the shared P4 runtime and preserves retry IDs."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.arguments import parser_for
from scripts.operations.commands.protection_backup_run import perform
from scripts.lib.i18n import translate
from scripts.operations.navigation import GROUPS, configure

ROOT = Path(__file__).resolve().parents[1]


class _Runtime:
    def __init__(self, state):
        self.state = state
        self.calls = []

    def execute(self, cluster_identity, policy_id, request_id):
        self.calls.append((cluster_identity, policy_id, request_id))
        return {"state": self.state, "record": {"recoveryPointId":
                "point-123" if self.state == "published" else None}}


class ProtectionBackupRunCommandTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.root = Path(self.temporary.name)
        self.args = parser_for("en").parse_args([
            "--lang", "en", "--protection-backup-run",
            "--policy-dir", str(self.root / "policies"),
            "--protection-history-dir", str(self.root / "history"),
            "--profile-dir", str(self.root / "profiles"),
            "--protection-artifact-dir", str(self.root / "artifacts"),
            "--policy-cluster-identity", "cluster-lab-0001",
            "--policy-id", "nightly-db",
        ])
        self.tr = lambda key, *values: translate("en", key, *values)

    def tearDown(self):
        self.temporary.cleanup()

    def test_command_uses_shared_factory_and_returns_published_point(self):
        runtime = _Runtime("published")
        output = StringIO()
        with patch("scripts.operations.commands.protection_backup_run.create_local_runtime",
                   return_value=runtime) as factory, redirect_stdout(output):
            result = perform(self.args, self.tr)
        self.assertEqual(result, 0)
        factory.assert_called_once_with(
            policy_directory=self.args.policy_dir,
            history_directory=self.args.protection_history_dir,
            profile_directory=self.args.profile_dir,
            artifact_directory=self.args.protection_artifact_dir,
            kubeconfig=self.args.kubeconfig,
            control_target=self.args.control_target,
            ssh_identity=self.args.ssh_identity,
            ssh_config=self.args.ssh_config,
        )
        self.assertEqual(runtime.calls[0][:2], ("cluster-lab-0001", "nightly-db"))
        self.assertRegex(runtime.calls[0][2], r"^req-[0-9a-f]{32}$")
        self.assertIn("point-123", output.getvalue())
        self.assertIn(runtime.calls[0][2], output.getvalue())

    def test_failed_or_unknown_result_returns_nonzero_and_prints_retry_identity(self):
        self.args.request_id = "req-known-123"
        runtime = _Runtime("publication-unknown")
        output = StringIO()
        with patch("scripts.operations.commands.protection_backup_run.create_local_runtime",
                   return_value=runtime), redirect_stdout(output):
            result = perform(self.args, self.tr)
        self.assertEqual(result, 1)
        self.assertEqual(runtime.calls, [("cluster-lab-0001", "nightly-db", "req-known-123")])
        self.assertIn("req-known-123", output.getvalue())

    def test_backup_menu_gathers_policy_identity_and_optional_request_id(self):
        self.assertIn("protection-backup-run", dict(GROUPS)["backup"])
        answers = iter(("", "", "cluster-lab-0001", "nightly-db", "req-retry-123"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
            self.assertTrue(configure(self.args, lambda key, *values: key))
        self.assertEqual(self.args.request_id, "req-retry-123")

    def test_official_06_entrypoint_dispatches_backup_run_and_reports_missing_policy(self):
        result = subprocess.run([
            "bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
            "--protection-backup-run", "--policy-dir", str(self.root / "policies"),
            "--profile-dir", str(self.root / "profiles"),
            "--protection-history-dir", str(self.root / "history"),
            "--protection-artifact-dir", str(self.root / "artifacts"),
            "--output-dir", str(self.root / "reports"),
            "--policy-cluster-identity", "cluster-lab-0001", "--policy-id", "missing",
        ], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not exist", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
