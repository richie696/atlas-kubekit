# SPDX-License-Identifier: MIT
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection import control_plane_restore_fetcher
from scripts.operations.protection.control_plane_restore_fetcher import (
    ProfiledS3ControlPlaneArtifactFetcher,
)


class References:
    def __init__(self):
        self.created = []

    def create_for_target(self, target_id):
        self.created.append(target_id)
        return object()


class ControlPlaneRestoreFetcherTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.directory = Path(self.temporary.name) / "artifacts"
        self.directory.mkdir(mode=0o700)
        self.references = References()
        self.fetcher = ProfiledS3ControlPlaneArtifactFetcher(
            self.references, "offsite-a", self.directory)
        self.request = {
            "schemaVersion": "control-plane-restore-request/v1beta1",
            "clusterIdentity": "cluster-lab-0001", "recoveryPointId": "point-01",
            "restoreRequestId": "restore-cp-01", "restoreTargetId": "cp-dr-isolated-01",
        }
        self.manifest = {
            "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": "point-01",
            "clusterIdentity": "cluster-lab-0001", "objectKind": "control-plane",
            "namespace": None, "objectName": "primary", "objectId": "cluster-cp-01",
            "policyId": "nightly-cp", "requestId": "request-01", "runId": "run-01",
            "targetId": "offsite-a", "parametersSha256": "a" * 64,
            "engineVersion": "etcd-3-6-8", "formatVersion": "atlas-control-plane-age-v2",
            "dataAt": "2026-12-01T01:00:00Z", "completedAt": "2026-12-01T01:00:01Z",
            "artifact": {"fileName": "payload.tar.age", "size": 1, "sha256": "b" * 64,
                          "encryption": "age", "recoveryKeyRef": "age/control-plane@v1"},
        }

    def tearDown(self):
        self.temporary.cleanup()

    def _fetch(self, store, cluster, point_id, destination):
        self.assertEqual(destination.name, self.manifest["artifact"]["fileName"])
        destination.write_bytes(b"ciphertext")
        destination.chmod(0o600)
        return self.manifest, destination

    def test_fetches_exact_control_plane_point_to_private_temporary_file(self):
        with patch.object(control_plane_restore_fetcher, "discover_recovery_points",
                          return_value=(self.manifest,)), \
                patch.object(control_plane_restore_fetcher, "fetch_recovery_point",
                             side_effect=self._fetch):
            with self.fetcher.fetch(self.request) as (manifest, artifact):
                self.assertEqual(manifest["recoveryPointId"], "point-01")
                self.assertEqual(artifact.read_bytes(), b"ciphertext")
                self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
                self.assertEqual(artifact.parent.stat().st_mode & 0o777, 0o700)
                temporary = artifact.parent
            self.assertFalse(temporary.exists())
        self.assertEqual(self.references.created, ["offsite-a"])

    def test_non_control_plane_or_mismatched_target_is_rejected_and_cleaned(self):
        for field, value in (("objectKind", "postgresql"), ("targetId", "other")):
            self.manifest[field] = value
            with patch.object(control_plane_restore_fetcher, "discover_recovery_points",
                              return_value=(self.manifest,)), \
                    patch.object(control_plane_restore_fetcher, "fetch_recovery_point",
                                 side_effect=self._fetch):
                with self.assertRaises(OperationError):
                    with self.fetcher.fetch(self.request):
                        pass
            self.manifest[field] = "control-plane" if field == "objectKind" else "offsite-a"
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_invalid_request_is_rejected_before_resolving_s3_profile(self):
        with self.assertRaises(OperationError):
            with self.fetcher.fetch(dict(self.request, restoreRequestId="bad")):
                pass
        self.assertEqual(self.references.created, [])


if __name__ == "__main__":
    unittest.main()
