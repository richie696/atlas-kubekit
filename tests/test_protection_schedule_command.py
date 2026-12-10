# SPDX-License-Identifier: MIT
"""U6 CLI synchronization of P1 policy configuration into P3 state."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from scripts.operations.arguments import parser_for
from scripts.operations.cli import perform
from scripts.operations.navigation import GROUPS, configure
from scripts.operations.protection.policy import PolicyStore
from scripts.operations.protection.scheduler import ScheduleStore


ROOT = Path(__file__).resolve().parents[1]


def policy(**changes):
    value = {
        "schemaVersion": "backup-policy/v1beta1", "policyId": "nightly",
        "clusterIdentity": "cluster-lab-0001", "objectKind": "postgresql",
        "objectId": "inventory-db", "namespace": None, "objectName": "inventory",
        "periodSeconds": 3600, "retentionCount": 4, "targetId": "offsite-a",
        "credentialRef": "secret://s3/profile@v1", "enabled": True,
    }
    value.update(changes)
    return value


class ProtectionScheduleCommandTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        root = Path(self.temporary.name)
        self.policy_dir, self.schedule_dir = root / "policies", root / "schedules"
        self.policies = PolicyStore(self.policy_dir)

    def tearDown(self):
        self.temporary.cleanup()

    def command_args(self, *args):
        return parser_for("en").parse_args([
            "--lang", "en", "--protection-schedule-sync",
            "--policy-dir", str(self.policy_dir), "--schedule-dir", str(self.schedule_dir), *args,
        ])

    @staticmethod
    def translate(key, *values):
        return key + " " + " ".join(str(value) for value in values) if values else key

    def test_sync_creates_schedule_and_reread_shows_updated_pause_and_period(self):
        self.policies.save(policy())
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(perform(self.command_args(), self.translate, None), 0)
        self.assertIn("nightly", output.getvalue())
        initial = ScheduleStore(self.schedule_dir).rows()[0]
        self.assertTrue(initial["enabled"])
        self.assertEqual(initial["periodSeconds"], 3600)

        self.policies.save(policy(periodSeconds=7200, enabled=False))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(perform(self.command_args(), self.translate, None), 0)
        updated = ScheduleStore(self.schedule_dir).rows()[0]
        self.assertFalse(updated["enabled"])
        self.assertEqual(updated["periodSeconds"], 7200)
        self.assertIn("7200", output.getvalue())

    def test_empty_policy_set_disables_existing_schedule_rows(self):
        store = ScheduleStore(self.schedule_dir)
        from datetime import datetime, timezone
        store.reconcile([policy()], datetime.now(timezone.utc))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(perform(self.command_args(), self.translate, None), 0)
        self.assertFalse(store.rows()[0]["enabled"])

    def test_public_06_command_syncs_without_kubernetes_access(self):
        self.policies.save(policy())
        result = subprocess.run([
            "bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
            "--policy-dir", str(self.policy_dir), "--schedule-dir", str(self.schedule_dir),
            "--protection-schedule-sync",
        ], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nightly", result.stdout)
        self.assertIn("next due", result.stdout)

    def test_backup_menu_exposes_schedule_sync_and_asks_for_private_directories(self):
        backup = dict(GROUPS)["backup"]
        self.assertIn("protection-schedule-sync", backup)
        args = self.command_args()
        answers = iter((str(self.policy_dir), str(self.schedule_dir)))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual(args.policy_dir, str(self.policy_dir))
        self.assertEqual(args.schedule_dir, str(self.schedule_dir))


if __name__ == "__main__":
    unittest.main()
