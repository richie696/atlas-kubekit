# SPDX-License-Identifier: MIT
import tempfile
from pathlib import Path
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.longhorn_restore_target import LonghornRestoreClusterRegistry
from scripts.operations.protection.reference_store import ProtectedReferenceStore


class _Api:
    def __init__(self, identity):
        self.identity = identity

    def cluster_identity(self):
        return self.identity


class LonghornRestoreTargetTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.directory = Path(self.temporary.name) / "profiles"
        self.registry = LonghornRestoreClusterRegistry(ProtectedReferenceStore(self.directory))

    def tearDown(self):
        self.temporary.cleanup()

    def test_restore_target_is_bound_to_current_cluster_identity(self):
        registration = self.registry.register_current_cluster(
            "restore-cluster-b", _Api("target-cluster-0002"))
        self.assertEqual(registration, {"restoreTargetId": "restore-cluster-b",
                                        "clusterIdentity": "target-cluster-0002"})
        self.assertEqual(self.registry.resolve("restore-cluster-b"), registration)

    def test_restore_target_binding_is_immutable(self):
        self.registry.register_current_cluster("restore-cluster-b", _Api("target-cluster-0002"))
        with self.assertRaises(OperationError) as raised:
            self.registry.register_current_cluster("restore-cluster-b", _Api("other-cluster-0003"))
        self.assertEqual(raised.exception.key, "ops.protection.reference_conflict")
        self.assertEqual(self.registry.resolve("restore-cluster-b")["clusterIdentity"],
                         "target-cluster-0002")

    def test_binding_rejects_unregistered_and_invalid_cluster_identity(self):
        with self.assertRaises(OperationError):
            self.registry.resolve("missing-restore-target")
        with self.assertRaises(OperationError):
            self.registry.register_current_cluster("restore-cluster-b", _Api("bad identity"))


if __name__ == "__main__":
    unittest.main()
