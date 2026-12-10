# SPDX-License-Identifier: MIT
from pathlib import Path
import json
import tempfile
import subprocess
import threading
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO
from scripts.operations.arguments import parser_for
from scripts.operations.cli import perform
from scripts.operations.navigation import GROUPS, configure

from scripts.operations.models import OperationError
from scripts.operations.protection.policy import PolicyStore, read_policy


ROOT = Path(__file__).resolve().parents[1]
SECRET = "should-never-be-written-as-a-credential"


def valid_policy(**changes):
    value = {
        "schemaVersion": "backup-policy/v1beta1",
        "policyId": "nightly-db",
        "clusterIdentity": "cluster-lab-0001",
        "objectKind": "postgresql",
        "objectId": "inventory-db",
        "namespace": None,
        "objectName": "inventory",
        "periodSeconds": 86400,
        "retentionCount": 14,
        "targetId": "offsite-a",
        "credentialRef": "secret://s3/profile-prod@v1",
        "enabled": True,
    }
    value.update(changes)
    return value


class BackupPolicyTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.directory = Path(self.temporary.name) / "policies"
        self.store = PolicyStore(self.directory)

    def tearDown(self):
        self.temporary.cleanup()

    def test_policy_save_show_and_list_are_schema_checked(self):
        saved = self.store.save(valid_policy())
        self.assertEqual(saved, read_policy(valid_policy()))
        self.assertEqual(self.store.get("nightly-db"), saved)
        self.assertEqual(self.store.list(), (saved,))
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        policy_files = list(self.directory.glob("policy-*.json"))
        self.assertEqual(len(policy_files), 1)
        self.assertEqual(policy_files[0].stat().st_mode & 0o777, 0o600)

    def test_same_policy_id_is_isolated_by_cluster_and_ambiguous_lookup_is_rejected(self):
        first = self.store.save(valid_policy())
        second = self.store.save(valid_policy(
            clusterIdentity="cluster-lab-0002", objectId="inventory-db-02"
        ))
        self.assertEqual(len(self.store.list()), 2)
        self.assertEqual(self.store.get("nightly-db", "cluster-lab-0001"), first)
        self.assertEqual(self.store.get("nightly-db", "cluster-lab-0002"), second)
        with self.assertRaises(OperationError) as raised:
            self.store.get("nightly-db")
        self.assertEqual(raised.exception.key, "ops.protection.policy_ambiguous")

    def test_legacy_policy_file_is_readable_and_migrated_on_same_identity_save(self):
        legacy = self.directory / "policy-nightly-db.json"
        legacy.write_text(json.dumps(valid_policy()), encoding="utf-8")
        legacy.chmod(0o600)
        self.assertEqual(self.store.get("nightly-db", "cluster-lab-0001"),
                         read_policy(valid_policy()))
        updated = self.store.save(valid_policy(periodSeconds=3600))
        self.assertEqual(self.store.get("nightly-db", "cluster-lab-0001"), updated)
        self.assertFalse(legacy.exists())
        self.assertEqual(len(self.store.list()), 1)

    def test_legacy_policy_remains_visible_when_new_cluster_uses_same_id(self):
        legacy = self.directory / "policy-nightly-db.json"
        legacy.write_text(json.dumps(valid_policy()), encoding="utf-8")
        legacy.chmod(0o600)
        second = self.store.save(valid_policy(
            clusterIdentity="cluster-lab-0002", objectId="inventory-db-02"
        ))
        self.assertEqual(self.store.get("nightly-db", "cluster-lab-0001"),
                         read_policy(valid_policy()))
        self.assertEqual(self.store.get("nightly-db", "cluster-lab-0002"), second)
        self.assertEqual(len(self.store.list()), 2)

    def test_conflicting_legacy_and_composite_records_are_rejected(self):
        self.store.save(valid_policy(periodSeconds=3600))
        legacy = self.directory / "policy-nightly-db.json"
        legacy.write_text(json.dumps(valid_policy(periodSeconds=7200)), encoding="utf-8")
        legacy.chmod(0o600)
        with self.assertRaises(OperationError):
            self.store.list()

    def test_schema_rejects_bad_object_period_retention_and_secret_values(self):
        invalid = (
            valid_policy(objectKind="control-plane", namespace="kube-system"),
            valid_policy(objectKind="persistentvolumeclaim", namespace=None),
            valid_policy(periodSeconds=59),
            valid_policy(periodSeconds=365 * 86400 + 1),
            valid_policy(periodSeconds=True),
            valid_policy(retentionCount=0),
            valid_policy(retentionCount=1001),
            valid_policy(credentialRef=SECRET),
            valid_policy(secretAccessKey=SECRET),
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(OperationError):
                read_policy(value)

    def test_failed_atomic_replacement_preserves_previous_policy(self):
        original = self.store.save(valid_policy())
        replacement = valid_policy(periodSeconds=3600)
        with patch("scripts.operations.protection.policy.atomic_json", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store.save(replacement)
        self.assertEqual(self.store.get("nightly-db"), original)

    def test_concurrent_updates_leave_one_complete_valid_policy(self):
        values = [valid_policy(periodSeconds=3600), valid_policy(periodSeconds=7200)]
        barrier = threading.Barrier(3)
        errors = []

        def write(value):
            try:
                barrier.wait(timeout=2)
                self.store.save(value)
            except Exception as exc:  # capture worker errors for the assertion thread
                errors.append(exc)

        writers = [threading.Thread(target=write, args=(value,)) for value in values]
        for writer in writers:
            writer.start()
        barrier.wait(timeout=2)
        for writer in writers:
            writer.join(timeout=3)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].key, "ops.error.locked")
        self.assertIn(self.store.get("nightly-db"), [read_policy(row) for row in values])

    def test_symlink_policy_file_is_rejected(self):
        target = self.directory / "external.json"
        target.write_text("{}")
        path = self.directory / "policy-nightly-db.json"
        path.symlink_to(target)
        with self.assertRaises(OperationError):
            self.store.get("nightly-db")
        with self.assertRaises(OperationError):
            self.store.save(valid_policy())

    def test_cli_save_show_and_list_use_the_policy_store(self):
        prefix = ["--lang", "en", "--policy-dir", str(self.directory)]
        save = parser_for("en").parse_args(prefix + [
            "--protection-policy-save", "--policy-id", "nightly-db",
            "--policy-cluster-identity", "cluster-lab-0001",
            "--policy-object-kind", "postgresql", "--policy-object-id", "inventory-db",
            "--policy-object-name", "inventory", "--policy-period-seconds", "86400",
            "--policy-retention-count", "14", "--policy-target-id", "offsite-a",
            "--policy-credential-ref", "secret://s3/profile-prod@v1",
            "--policy-source-config-ref", "source://postgresql/inventory-db@v1",
            "--policy-recovery-key-ref", "age/restore-manager@v1",
        ])
        tr = lambda key, *values: key + " " + " ".join(map(str, values)) if values else key
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(perform(save, tr, None), 0)
        self.assertIn("nightly-db", output.getvalue())
        saved_policy = self.store.get("nightly-db", "cluster-lab-0001")
        self.assertEqual(saved_policy["schemaVersion"], "backup-policy/v1beta2")
        self.assertEqual(saved_policy["sourceConfigRef"], "source://postgresql/inventory-db@v1")
        self.assertEqual(saved_policy["recoveryKeyRef"], "age/restore-manager@v1")

        for action, extras in (("--protection-policy-show", ["--policy-id", "nightly-db",
                                                               "--policy-cluster-identity", "cluster-lab-0001"]),
                               ("--protection-policy-list", [])):
            args = parser_for("en").parse_args(prefix + [action] + extras)
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(perform(args, tr, None), 0)
            self.assertIn("cluster-lab-0001", output.getvalue())
        self.assertIn("secret://s3/profile-prod@v1", output.getvalue())
        self.assertNotIn(SECRET, output.getvalue())
        policy_file = next(self.directory.glob("policy-*.json"))
        self.assertNotIn(SECRET.encode(), policy_file.read_bytes())

    def test_cli_show_requires_cluster_identity_when_policy_id_is_ambiguous(self):
        self.store.save(valid_policy())
        self.store.save(valid_policy(clusterIdentity="cluster-lab-0002", objectId="inventory-db-02"))
        args = parser_for("en").parse_args([
            "--lang", "en", "--policy-dir", str(self.directory),
            "--protection-policy-show", "--policy-id", "nightly-db",
        ])
        with self.assertRaises(OperationError) as raised:
            perform(args, lambda key, *values: key, None)
        self.assertEqual(raised.exception.key, "ops.protection.policy_ambiguous")

    def test_backup_menu_offers_policy_commands_and_gathers_save_fields(self):
        backup = dict(GROUPS)["backup"]
        self.assertTrue({"protection-policy-save", "protection-policy-show",
                         "protection-policy-list"}.issubset(backup))
        args = parser_for("en").parse_args([
            "--lang", "en", "--protection-policy-save", "--policy-dir", str(self.directory)
        ])
        answers = iter(("", "nightly-db", "cluster-lab-0001", "inventory-db", "inventory",
                        "86400", "14", "offsite-a", "secret://s3/profile-prod@v1", "3",
                        "source://postgresql/inventory-db@v1", "age/restore-manager@v1", "1"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual((args.policy_object_kind, args.policy_namespace, args.policy_disabled),
                         ("postgresql", None, False))
        self.assertEqual(args.policy_period_seconds, 86400)

    def test_public_06_script_saves_and_reads_a_policy_without_cluster_access(self):
        command = ["bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
                   "--policy-dir", str(self.directory)]
        saved = subprocess.run(command + [
            "--protection-policy-save", "--policy-id", "nightly-db",
            "--policy-cluster-identity", "cluster-lab-0001",
            "--policy-object-kind", "postgresql", "--policy-object-id", "inventory-db",
            "--policy-object-name", "inventory", "--policy-period-seconds", "86400",
            "--policy-retention-count", "14", "--policy-target-id", "offsite-a",
            "--policy-credential-ref", "secret://s3/profile-prod@v1",
            "--policy-source-config-ref", "source://postgresql/inventory-db@v1",
            "--policy-recovery-key-ref", "age/restore-manager@v1",
        ], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        listed = subprocess.run(command + ["--protection-policy-list"], cwd=ROOT,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("nightly-db", listed.stdout)
        self.assertIn("cluster-lab-0001", listed.stdout)
        loaded = self.store.get("nightly-db", "cluster-lab-0001")
        self.assertEqual(loaded["schemaVersion"], "backup-policy/v1beta2")

    def test_v2_cli_save_rejects_missing_recovery_key_reference(self):
        args = parser_for("en").parse_args([
            "--lang", "en", "--policy-dir", str(self.directory),
            "--protection-policy-save", "--policy-id", "nightly-cp",
            "--policy-cluster-identity", "cluster-lab-0001",
            "--policy-object-kind", "control-plane", "--policy-object-id", "control-plane-1",
            "--policy-object-name", "cluster-lab", "--policy-period-seconds", "86400",
            "--policy-retention-count", "14", "--policy-target-id", "offsite-a",
            "--policy-credential-ref", "secret://s3/profile-prod@v1",
        ])
        with self.assertRaises(OperationError):
            perform(args, lambda key, *values: key, None)
        self.assertEqual(self.store.list(), ())

    def test_v2_cli_save_rejects_missing_postgresql_source_reference(self):
        args = parser_for("en").parse_args([
            "--lang", "en", "--policy-dir", str(self.directory),
            "--protection-policy-save", "--policy-id", "nightly-db",
            "--policy-cluster-identity", "cluster-lab-0001",
            "--policy-object-kind", "postgresql", "--policy-object-id", "inventory-db",
            "--policy-object-name", "inventory", "--policy-period-seconds", "86400",
            "--policy-retention-count", "14", "--policy-target-id", "offsite-a",
            "--policy-credential-ref", "secret://s3/profile-prod@v1",
            "--policy-recovery-key-ref", "age/restore-manager@v1",
        ])
        with self.assertRaises(OperationError):
            perform(args, lambda key, *values: key, None)
        self.assertEqual(self.store.list(), ())

    def test_v2_cli_save_allows_pvc_without_database_or_age_references(self):
        args = parser_for("en").parse_args([
            "--lang", "en", "--policy-dir", str(self.directory),
            "--protection-policy-save", "--policy-id", "nightly-volume",
            "--policy-cluster-identity", "cluster-lab-0001",
            "--policy-object-kind", "persistentvolumeclaim", "--policy-object-id",
            "12345678-1234-1234-1234-123456789abc", "--policy-namespace", "data",
            "--policy-object-name", "volume-data", "--policy-period-seconds", "86400",
            "--policy-retention-count", "14", "--policy-target-id", "offsite-a",
            "--policy-credential-ref", "secret://s3/profile-prod@v1",
        ])
        perform(args, lambda key, *values: key, None)
        saved = self.store.get("nightly-volume", "cluster-lab-0001")
        self.assertEqual(saved["schemaVersion"], "backup-policy/v1beta2")
        self.assertIsNone(saved["sourceConfigRef"])
        self.assertIsNone(saved["recoveryKeyRef"])


if __name__ == "__main__":
    unittest.main()
