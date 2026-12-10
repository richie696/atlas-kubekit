# SPDX-License-Identifier: MIT
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_backup import ControlPlaneBackupEngine
from scripts.operations.protection.longhorn_backup import LonghornPVCBackupEngine
from scripts.operations.protection.postgresql_backup import PostgreSQLSource
from scripts.operations.protection.reference_backup_provider import ReferenceBackupEngineProvider
from scripts.operations.protection.runtime_composition import PreparedBackupEngine


SOURCE = PostgreSQLSource("db.example.test", 5432,
                          "secret://postgresql/inventory@v1", "age/key@v1")


class _References:
    def resolve_source_config(self, reference, recovery_key_ref):
        if (reference, recovery_key_ref) != ("source://postgresql/inventory@v1", "age/key@v1"):
            raise OperationError("ops.protection.reference_missing")
        return SOURCE

    def resolve(self, reference):
        if reference != "age/key@v1":
            raise OperationError("ops.protection.reference_missing")
        return "age1" + "a" * 58


def _inputs(kind, **changes):
    value = {
        "clusterIdentity": "cluster-lab-0001", "policyId": "nightly",
        "objectKind": kind, "objectId": "inventory-db", "namespace": None,
        "objectName": "inventory", "targetId": "offsite-a",
        "sourceConfigRef": "source://postgresql/inventory@v1",
        "recoveryKeyRef": "age/key@v1",
    }
    value.update(changes)
    return value


class ReferenceBackupProviderTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.provider = ReferenceBackupEngineProvider(
            _References(), Path(self.temporary.name) / "artifacts")

    def tearDown(self):
        self.temporary.cleanup()

    def test_postgresql_provider_resolves_source_and_returns_public_execution_contract(self):
        with patch("scripts.operations.protection.postgresql_backup.PostgreSQLBackupEngine.engine_version",
                   return_value="server16-8-dump16-8-age1-2-1") as version:
            prepared = self.provider.prepare(_inputs("postgresql"))
        self.assertIsInstance(prepared, PreparedBackupEngine)
        self.assertEqual(prepared.engine_version, "server16-8-dump16-8-age1-2-1")
        self.assertEqual(prepared.format_version, "pg-custom-age-v1")
        self.assertEqual(len(prepared.parameters_sha256), 64)
        version.assert_called_once_with("inventory")
        self.assertNotIn("credentialRef", _inputs("postgresql"))

    def test_control_plane_provider_binds_the_versioned_age_recipient_reference(self):
        with (patch("scripts.operations.protection.reference_backup_provider.backup.ensure_etcd_tools"),
              patch("scripts.operations.protection.reference_backup_provider.backup.etcd_version",
                    return_value="3.6.8")):
            prepared = self.provider.prepare(_inputs("control-plane", sourceConfigRef=None))
        self.assertIsInstance(prepared.engine, ControlPlaneBackupEngine)
        self.assertEqual(prepared.engine_version, "etcd-3-6-8")
        self.assertEqual(prepared.format_version, "atlas-control-plane-age-v2")
        self.assertEqual(prepared.engine.recovery_key_ref, "age/key@v1")

    def test_missing_refs_and_unregistered_longhorn_engine_fail_closed(self):
        with self.assertRaises(OperationError):
            self.provider.prepare(_inputs("postgresql", sourceConfigRef=None))
        with self.assertRaises(OperationError) as raised:
            self.provider.prepare(_inputs("persistentvolumeclaim"))
        self.assertEqual(raised.exception.key, "ops.protection.engine_unavailable")

    def test_longhorn_provider_requires_and_injects_the_narrow_cluster_boundaries(self):
        class Api:
            pass

        class TargetResolver:
            pass

        provider = ReferenceBackupEngineProvider(
            _References(), Path(self.temporary.name) / "artifacts-lh",
            longhorn_api=Api(), longhorn_targets=TargetResolver())
        prepared = provider.prepare(_inputs(
            "persistentvolumeclaim", objectId="pvc-uid-0001", namespace="app-data",
            objectName="database", recoveryKeyRef=None, sourceConfigRef=None))
        self.assertIsInstance(prepared.engine, LonghornPVCBackupEngine)
        self.assertEqual(prepared.format_version, "atlas-longhorn-native-v1")
        self.assertEqual(prepared.engine_version, "longhorn-cr-v1beta2")


if __name__ == "__main__":
    unittest.main()
