# SPDX-License-Identifier: MIT
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_source_target import ControlPlaneSourceTargetStore


class ControlPlaneSourceTargetStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)
        self.identity = self.root / "source-key"
        self.identity.write_text("private reference\n", encoding="utf-8")
        self.identity.chmod(0o600)
        self.store = ControlPlaneSourceTargetStore(self.root / "profiles")

    def tearDown(self):
        self.temp.cleanup()

    def save(self, **overrides):
        values = dict(
            target_id="source-cp-01", cluster_identity="cluster-lab-0001",
            host="10.20.1.23", ssh_user="ubuntu", ssh_port=22,
            host_key_fingerprint="SHA256:" + "A" * 43,
            ssh_identity_file=str(self.identity), api_vip="10.20.1.30",
        )
        values.update(overrides)
        target_id = values.pop("target_id")
        cluster_identity = values.pop("cluster_identity")
        return self.store.save(target_id, cluster_identity, **values)

    def test_source_target_is_immutable_and_bound_to_cluster_identity(self):
        path = self.save()
        source = self.store.resolve("cluster-lab-0001")
        self.assertEqual(source.source_target_id, "source-cp-01")
        self.assertEqual(source.api_vip, "10.20.1.30")
        self.assertTrue(source.read_only_source)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path, self.save())
        with self.assertRaises(OperationError):
            self.save(api_vip="10.20.1.31")

    def test_invalid_identity_host_vip_fingerprint_or_key_is_rejected(self):
        self.save()
        invalid = (
            {"cluster_identity": "cluster with spaces"},
            {"host": "10.20.1.999"},
            {"api_vip": "10.20.1.23"},
            {"host_key_fingerprint": "SHA256:invalid"},
            {"ssh_port": True},
        )
        for update in invalid:
            with self.subTest(update=update), self.assertRaises(OperationError):
                fresh = ControlPlaneSourceTargetStore(self.root / ("other-" + str(len(update))))
                values = dict(
                    target_id="source-cp-02", cluster_identity="cluster-lab-0002",
                    host="10.20.1.23", ssh_user="ubuntu", ssh_port=22,
                    host_key_fingerprint="SHA256:" + "A" * 43,
                    ssh_identity_file=str(self.identity), api_vip="10.20.1.30",
                )
                values.update(update)
                target_id, cluster = values.pop("target_id"), values.pop("cluster_identity")
                fresh.save(target_id, cluster, **values)

    def test_missing_cluster_registration_fails_closed(self):
        with self.assertRaises(OperationError):
            self.store.resolve("cluster-lab-0001")


if __name__ == "__main__":
    unittest.main()
