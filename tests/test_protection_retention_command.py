# SPDX-License-Identifier: MIT
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.operations import cli
from scripts.operations.arguments import parser_for
from scripts.operations.commands import protection_retention
from scripts.operations.models import OperationError
from scripts.operations.navigation import GROUPS, configure, menu


class ProtectionRetentionCommandTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.policy_dir = self.root / "policies"
        self.plan_dir = self.root / "plans"
        self.policy = {
            "schemaVersion": "backup-policy/v1beta1",
            "policyId": "nightly-db",
            "clusterIdentity": "cluster-01",
            "objectKind": "postgresql",
            "objectId": "db-01",
            "namespace": None,
            "objectName": "inventory",
            "periodSeconds": 3600,
            "retentionCount": 2,
            "targetId": "offsite-a",
            "credentialRef": "secret://s3/archive@v1",
            "enabled": True,
        }
        self.plan = {
            "schemaVersion": "s3-retention-plan/v1beta1",
            "targetId": "offsite-a",
            "clusterIdentity": "cluster-01",
            "policyId": "nightly-db",
            "retentionCount": 2,
            "protectedRecoveryPointIds": ["point-2", "point-3"],
            "insufficientVerifiedPoints": False,
            "actions": [{
                "manifest": {"recoveryPointId": "point-1"},
                "deleteArtifact": True,
            }],
        }

    def tearDown(self):
        self.temporary.cleanup()

    def args(self, action, **overrides):
        values = dict(
            action=action, policy_dir=str(self.policy_dir),
            retention_plan_dir=str(self.plan_dir),
            retention_cluster_identity="cluster-01", retention_policy_id="nightly-db",
            retention_plan_id=None, retention_confirm=None,
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    def patch_context(self):
        return (
            patch.object(protection_retention.PolicyStore, "get", return_value=self.policy),
            patch.object(protection_retention.S3Config, "from_env", return_value=object()),
            patch.object(protection_retention, "S3Store", return_value=SimpleNamespace(target_id="offsite-a")),
        )

    def test_preview_persists_private_digest_bound_plan_and_displays_typed_confirmation(self):
        output = io.StringIO()
        with self.patch_context()[0], self.patch_context()[1], self.patch_context()[2], \
             patch.object(protection_retention, "preview_policy_retention", return_value=self.plan), \
             contextlib.redirect_stdout(output):
            self.assertEqual(protection_retention.perform(
                self.args("protection-retention-preview"), lambda key, *values: key), 0)

        response = json.loads(output.getvalue())
        self.assertEqual(response["actions"], [{"recoveryPointId": "point-1", "deleteArtifact": True}])
        self.assertEqual(response["confirmation"],
                         f"DELETE cluster-01/nightly-db/{response['planId']}")
        saved = self.plan_dir / f"plan-{response['planId']}.json"
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(saved.read_text())["plan"], self.plan)

    def test_execute_requires_exact_confirmation_before_store_or_delete(self):
        plan_id = protection_retention._plan_id(self.plan)
        path = protection_retention._plan_path(self.plan_dir, plan_id)
        protection_retention.atomic_json(path, {
            "schemaVersion": protection_retention._ENVELOPE_VERSION,
            "planId": plan_id, "plan": self.plan,
        })
        args = self.args("protection-retention-execute", retention_plan_id=plan_id,
                         retention_confirm="DELETE wrong")
        with patch.object(protection_retention.PolicyStore, "get", return_value=self.policy), \
             patch.object(protection_retention, "execute_policy_retention") as execute:
            with self.assertRaises(OperationError) as raised:
                protection_retention.perform(args, lambda key, *values: key)
        self.assertEqual(raised.exception.key, "ops.protection.confirmation_required")
        execute.assert_not_called()

    def test_execute_checks_plan_digest_and_context_then_resumes_cleanup(self):
        plan_id = protection_retention._plan_id(self.plan)
        path = protection_retention._plan_path(self.plan_dir, plan_id)
        protection_retention.atomic_json(path, {
            "schemaVersion": protection_retention._ENVELOPE_VERSION,
            "planId": plan_id, "plan": self.plan,
        })
        args = self.args(
            "protection-retention-execute", retention_plan_id=plan_id,
            retention_confirm=f"DELETE cluster-01/nightly-db/{plan_id}",
        )
        with self.patch_context()[0], self.patch_context()[1], self.patch_context()[2], \
             patch.object(protection_retention, "execute_policy_retention", return_value={
                 "deletedRecoveryPointIds": ["point-1"],
                 "retainedRecoveryPointIds": ["point-2", "point-3"],
                 "sharedArtifactsPreserved": [], "insufficientVerifiedPoints": False,
                 "alreadyCompleted": False,
             }) as execute, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(protection_retention.perform(args, lambda key, *values: key), 0)
        self.assertFalse(path.exists())
        self.assertEqual(execute.call_args.args[1], self.plan)
        result = json.loads(output.getvalue())
        self.assertEqual(result["deletedRecoveryPointIds"], ["point-1"])

    def test_modified_saved_plan_is_rejected_without_deletion(self):
        plan_id = protection_retention._plan_id(self.plan)
        path = protection_retention._plan_path(self.plan_dir, plan_id)
        forged = dict(self.plan, retentionCount=1)
        protection_retention.atomic_json(path, {
            "schemaVersion": protection_retention._ENVELOPE_VERSION,
            "planId": plan_id, "plan": forged,
        })
        with patch.object(protection_retention, "execute_policy_retention") as execute:
            with self.assertRaises(OperationError):
                protection_retention._read_plan(path, plan_id)
        execute.assert_not_called()

    def test_policy_scope_and_target_must_match(self):
        other_cluster = dict(self.policy, clusterIdentity="cluster-02")
        with patch.object(protection_retention.PolicyStore, "get", return_value=other_cluster), \
             patch.object(protection_retention, "S3Store") as store:
            with self.assertRaises(OperationError):
                protection_retention._context(self.args("protection-retention-preview"))
        store.assert_not_called()

        with patch.object(protection_retention.PolicyStore, "get", return_value=self.policy), \
             patch.object(protection_retention.S3Config, "from_env", return_value=object()), \
             patch.object(protection_retention, "S3Store", return_value=SimpleNamespace(target_id="other")):
            with self.assertRaises(OperationError):
                protection_retention._context(self.args("protection-retention-preview"))

    def test_context_reads_policy_by_composite_identity(self):
        policies = protection_retention.PolicyStore(self.policy_dir)
        policies.save(self.policy)
        policies.save(dict(self.policy, clusterIdentity="cluster-02", targetId="offsite-b"))
        with patch.object(protection_retention.S3Config, "from_env", return_value=object()), \
             patch.object(protection_retention, "S3Store",
                          return_value=SimpleNamespace(target_id="offsite-a")):
            policy, _ = protection_retention._context(
                self.args("protection-retention-preview")
            )
        self.assertEqual(policy, self.policy)

    def test_cli_menu_and_interactive_flow_expose_preview_and_execute(self):
        self.assertIn("protection-retention-preview", dict(GROUPS)["backup"])
        self.assertIn("protection-retention-execute", dict(GROUPS)["backup"])
        for locale in ("en", "zh_cn", "zh_tw"):
            parser_for(locale)
        args = parser_for("en").parse_args([
            "--protection-retention-preview", "--retention-cluster-identity", "cluster-01",
            "--retention-policy-id", "nightly-db",
        ])
        self.assertEqual(args.action, "protection-retention-preview")

        interactive = self.args("protection-retention-execute")
        with patch("builtins.input", side_effect=[str(self.policy_dir), str(self.plan_dir),
                                                   "cluster-01", "nightly-db", "plan", "DELETE phrase"]):
            self.assertTrue(configure(interactive, lambda key, *values: key))
        self.assertEqual(interactive.retention_confirm, "DELETE phrase")

        executions = []
        backup_group = tuple(name for name, _ in GROUPS).index("backup") + 1
        retention_preview = dict(GROUPS)["backup"].index("protection-retention-preview") + 1
        with patch("builtins.input", side_effect=[
            str(backup_group), str(retention_preview), str(self.policy_dir), str(self.plan_dir),
            "cluster-01", "nightly-db", "0",
        ]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(menu(parser_for("en").parse_args([]),
                                  lambda key, *values: key,
                                  lambda current, tr: executions.append(current) or 0), 0)
        self.assertEqual([item.action for item in executions], ["protection-retention-preview"])

    def test_cli_dispatches_retention_action(self):
        args = SimpleNamespace(action="protection-retention-preview")
        with patch.object(cli.protection_retention_commands, "perform", return_value=3) as handler:
            self.assertEqual(cli.perform(args, lambda key, *values: key, ()), 3)
        handler.assert_called_once_with(args, unittest.mock.ANY)


if __name__ == "__main__":
    unittest.main()
