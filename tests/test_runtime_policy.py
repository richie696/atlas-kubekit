# SPDX-License-Identifier: MIT
"""P4 runtime policy v1beta2 contract tests."""
import unittest
from pathlib import Path
import tempfile

from scripts.operations.models import OperationError
from scripts.operations.protection.runtime_policy import read_runtime_policy
from scripts.operations.protection.policy import PolicyStore
from tests.test_backup_policy import valid_policy


def runtime_policy(**updates):
    value = valid_policy()
    value["schemaVersion"] = "backup-policy/v1beta2"
    value["sourceConfigRef"] = "source://postgresql/inventory-db@v1"
    value["recoveryKeyRef"] = "age/restore-manager@v1"
    value.update(updates)
    return value


class RuntimePolicyContractTest(unittest.TestCase):
    def test_postgresql_requires_independent_source_and_recovery_references(self):
        result = read_runtime_policy(runtime_policy())
        self.assertEqual(result["credentialRef"], "secret://s3/profile-prod@v1")
        self.assertEqual(result["sourceConfigRef"], "source://postgresql/inventory-db@v1")
        self.assertEqual(result["recoveryKeyRef"], "age/restore-manager@v1")

    def test_control_plane_requires_recovery_key_but_has_no_source_reference(self):
        value = runtime_policy(objectKind="control-plane", objectName="cluster-etcd",
                               objectId="cluster-etcd", sourceConfigRef=None)
        self.assertEqual(read_runtime_policy(value)["sourceConfigRef"], None)

    def test_longhorn_policy_has_no_postgresql_or_age_reference(self):
        value = runtime_policy(objectKind="persistentvolumeclaim", objectId="data-pvc",
                               namespace="apps", sourceConfigRef=None, recoveryKeyRef=None)
        self.assertEqual(read_runtime_policy(value)["objectKind"], "persistentvolumeclaim")

    def test_legacy_policy_is_rejected_without_implicit_reference_migration(self):
        value = valid_policy()
        with self.assertRaises(OperationError):
            read_runtime_policy(value)

    def test_invalid_or_missing_reference_is_rejected(self):
        invalid_values = (
            runtime_policy(sourceConfigRef="secret://postgresql/db@v1"),
            runtime_policy(recoveryKeyRef="age/restore-manager"),
            runtime_policy(sourceConfigRef=None),
            runtime_policy(recoveryKeyRef=None),
            runtime_policy(extra="unexpected"),
        )
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(OperationError):
                    read_runtime_policy(value)

    def test_policy_store_persists_runtime_schema_and_keeps_explicit_identity(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            store = PolicyStore(Path(root) / "policies")
            runtime = runtime_policy()
            saved = store.save(runtime)
            self.assertEqual(saved, read_runtime_policy(runtime))
            self.assertEqual(store.get("nightly-db", "cluster-lab-0001"), saved)
            self.assertEqual(store.list(), (saved,))
            self.assertEqual(store.path_for(saved).stat().st_mode & 0o777, 0o600)

    def test_explicit_runtime_policy_supersedes_legacy_only_for_same_composite_identity(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            store = PolicyStore(Path(root) / "policies")
            legacy = valid_policy()
            store.save(legacy)
            runtime = runtime_policy()
            saved = store.save(runtime)
            self.assertEqual(store.get("nightly-db", "cluster-lab-0001"), saved)
            self.assertEqual(store.list(), (saved,))

            other = valid_policy(clusterIdentity="cluster-lab-0002", objectId="inventory-db-02")
            store.save(other)
            self.assertEqual(len(store.list()), 2)
            with self.assertRaises(OperationError) as raised:
                store.get("nightly-db")
            self.assertEqual(raised.exception.key, "ops.protection.policy_ambiguous")


if __name__ == "__main__":
    unittest.main()
