# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.longhorn_target_registry import LonghornBackupTargetRegistry
from scripts.operations.protection.reference_store import ProtectedReferenceStore


class _Api:
    def __init__(self, cluster="cluster-lab-0001", available=True, url="s3://bucket/path?secret=hidden"):
        self.identity = cluster
        self.available = available
        self.url = url

    def cluster_identity(self):
        return self.identity

    def get(self, kind, name, namespace):
        if (kind, name, namespace) != ("backuptargets.longhorn.io", "remote-a", "longhorn-system"):
            raise AssertionError("unexpected target lookup")
        return {"metadata": {"name": name}, "spec": {"backupTargetURL": self.url},
                "status": {"available": self.available}}


class LonghornTargetRegistryTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.directory = Path(self.temporary.name) / "profiles"
        self.store = ProtectedReferenceStore(self.directory)
        self.registry = LonghornBackupTargetRegistry(self.store)

    def tearDown(self):
        self.temporary.cleanup()

    def test_registers_immutable_cluster_scoped_binding_without_persisting_url(self):
        saved = self.registry.register_current_cluster("offsite-a", "remote-a", _Api())
        self.assertEqual(saved, {"targetId": "offsite-a", "clusterIdentity": "cluster-lab-0001",
                                 "backupTargetName": "remote-a"})
        binding = self.registry.resolve("offsite-a", "cluster-lab-0001")
        self.assertEqual(binding["backupTargetName"], "remote-a")
        self.assertEqual(len(binding["backupTargetUrlSha256"]), 64)
        content = " ".join(path.read_text(encoding="utf-8") for path in self.directory.rglob("*.json"))
        self.assertNotIn("s3://bucket/path", content)

    def test_same_logical_target_id_is_independent_for_another_cluster(self):
        self.registry.register_current_cluster("offsite-a", "remote-a", _Api())
        self.registry.register_current_cluster(
            "offsite-a", "remote-a", _Api(cluster="cluster-lab-0002"))
        self.assertEqual(self.registry.resolve("offsite-a", "cluster-lab-0001"),
                         self.registry.resolve("offsite-a", "cluster-lab-0002"))

    def test_registration_refuses_unavailable_or_changed_target_binding(self):
        with self.assertRaises(OperationError) as unavailable:
            self.registry.register_current_cluster("offsite-a", "remote-a", _Api(available=False))
        self.assertEqual(unavailable.exception.key, "ops.protection.longhorn_target")
        self.registry.register_current_cluster("offsite-a", "remote-a", _Api())
        with self.assertRaises(OperationError) as conflict:
            self.registry.register_current_cluster(
                "offsite-a", "remote-a", _Api(url="s3://bucket/changed"))
        self.assertEqual(conflict.exception.key, "ops.protection.reference_conflict")

    def test_cluster_identity_is_part_of_the_lookup_and_records_are_private(self):
        self.registry.register_current_cluster("offsite-a", "remote-a", _Api())
        with self.assertRaises(OperationError):
            self.registry.resolve("offsite-a", "cluster-lab-0002")
        record = next((self.directory / "longhorn-targets").glob("*.json"))
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("s3://", json.dumps(json.loads(record.read_text(encoding="utf-8"))))


if __name__ == "__main__":
    unittest.main()
