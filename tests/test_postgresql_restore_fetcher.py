# SPDX-License-Identifier: MIT
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection import postgresql_restore_fetcher
from scripts.operations.protection.postgresql_restore_fetcher import ProfiledS3PostgreSQLArtifactFetcher


class References:
    def __init__(self):
        self.created = []

    def create_for_target(self, target_id):
        self.created.append(target_id)
        return object()


class PostgreSQLRestoreFetcherTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.directory = self.root / "artifacts"
        self.directory.mkdir(mode=0o700)
        self.references = References()
        self.fetcher = ProfiledS3PostgreSQLArtifactFetcher(
            self.references, "offsite-a", self.directory)
        self.request = {
            "schemaVersion": "postgresql-restore-request/v1beta1",
            "clusterIdentity": "cluster-lab-0001", "recoveryPointId": "rp-001",
            "restoreRequestId": "restore-001", "restoreTargetId": "pg-dr-isolated",
            "targetDatabase": "inventory_restored",
        }
        self.manifest = {
            "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": "rp-001",
            "clusterIdentity": "cluster-lab-0001", "objectKind": "postgresql",
            "namespace": None, "objectName": "inventory", "objectId": "inventory-db",
            "policyId": "nightly-db", "requestId": "request-001", "runId": "run-001",
            "targetId": "offsite-a", "parametersSha256": "a" * 64,
            "engineVersion": "server16-dump16-age1", "formatVersion": "pg-custom-age-v1",
            "dataAt": "2026-12-01T01:00:00Z", "completedAt": "2026-12-01T01:00:01Z",
            "artifact": {"fileName": "backup.age", "size": 1, "sha256": "b" * 64,
                          "encryption": "age", "recoveryKeyRef": "age/restore@v1"},
        }

    def tearDown(self):
        self.temporary.cleanup()

    def _fetch(self, store, cluster, point_id, destination):
        self.assertEqual(destination.name, self.manifest["artifact"]["fileName"])
        destination.write_bytes(b"x")
        destination.chmod(0o600)
        return self.manifest, destination

    def test_uses_selected_registered_target_and_cleans_private_artifact(self):
        with patch.object(postgresql_restore_fetcher, "discover_recovery_points",
                          return_value=(self.manifest,)), \
                patch.object(postgresql_restore_fetcher, "fetch_recovery_point",
                             side_effect=self._fetch):
            with self.fetcher.fetch(self.request) as (manifest, artifact):
                self.assertEqual(manifest["recoveryPointId"], "rp-001")
                self.assertEqual(artifact.read_bytes(), b"x")
                self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
                self.assertEqual(artifact.parent.stat().st_mode & 0o777, 0o700)
                temporary_directory = artifact.parent
            self.assertFalse(temporary_directory.exists())
        self.assertEqual(self.references.created, ["offsite-a"])

    def test_mismatched_point_or_target_is_rejected_and_cleaned(self):
        with patch.object(postgresql_restore_fetcher, "discover_recovery_points",
                          return_value=(self.manifest,)), \
                patch.object(postgresql_restore_fetcher, "fetch_recovery_point",
                             side_effect=self._fetch):
            self.manifest["recoveryPointId"] = "rp-other"
            with self.assertRaises(OperationError) as point:
                with self.fetcher.fetch(self.request):
                    pass
            self.assertEqual(point.exception.key, "ops.protection.recovery_point_missing")
        self.manifest["recoveryPointId"] = "rp-001"
        self.manifest["targetId"] = "other-target"
        with patch.object(postgresql_restore_fetcher, "discover_recovery_points",
                          return_value=(self.manifest,)), \
                patch.object(postgresql_restore_fetcher, "fetch_recovery_point",
                             side_effect=self._fetch):
            with self.assertRaises(OperationError):
                with self.fetcher.fetch(self.request):
                    pass
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_invalid_request_is_rejected_before_s3_target_resolution(self):
        request = dict(self.request, targetDatabase="drop;database")
        with self.assertRaises(OperationError):
            with self.fetcher.fetch(request):
                pass
        self.assertEqual(self.references.created, [])


if __name__ == "__main__":
    unittest.main()
