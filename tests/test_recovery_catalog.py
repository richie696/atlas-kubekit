# SPDX-License-Identifier: MIT
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.recovery_catalog import (
    list_recovery_point_previews,
    select_recovery_point_preview,
)
from scripts.operations.protection.s3_store import S3Object


EXAMPLES = Path(__file__).resolve().parents[1] / "examples/recovery-point-manifests.json"


class MemoryStore:
    target_id = "offsite-a"

    def __init__(self):
        self.objects = {}
        self.failure = None

    def get(self, key):
        if key not in self.objects:
            raise OperationError("ops.protection.s3_artifact_missing")
        return self.objects[key]

    def list(self, prefix, continuation_token=None):
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        return tuple(S3Object(key, len(self.objects[key]), "") for key in keys), None

    def head(self, key):
        if self.failure:
            raise self.failure
        if key not in self.objects:
            from scripts.operations.protection.object_store import ObjectStoreError
            raise ObjectStoreError(404, "not-found")
        return S3Object(key, len(self.objects[key]), "")

    def get_to_file(self, key, destination, *, max_bytes=None):
        if key not in self.objects:
            from scripts.operations.protection.object_store import ObjectStoreError
            raise ObjectStoreError(404, "not-found")
        payload = self.objects[key]
        if max_bytes is not None and len(payload) > max_bytes:
            from scripts.operations.protection.object_store import ObjectStoreError
            raise ObjectStoreError(0, "response-too-large")
        Path(destination).write_bytes(payload)
        Path(destination).chmod(0o600)

    def publish(self, point, payload=b"encrypted-fixture"):
        marker_key = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
        self.objects[marker_key] = json.dumps(point).encode()
        artifact = point["artifact"]
        if "fileName" not in artifact:
            return None
        key = (f"{point['clusterIdentity']}/{point['policyId']}/{point['recoveryPointId']}/"
               f"{point['runId']}/{artifact['fileName']}")
        self.objects[key] = payload
        return key


class RecoveryCatalogTest(unittest.TestCase):
    def setUp(self):
        self.postgres, self.control, self.pvc = json.loads(EXAMPLES.read_text())
        self.store = MemoryStore()
        self.artifact = b"encrypted-fixture"
        self.postgres["artifact"].update(
            size=len(self.artifact),
            sha256=hashlib.sha256(self.artifact).hexdigest(),
        )
        self.artifact_key = self.store.publish(self.postgres, self.artifact)

    def test_preview_is_scoped_by_cluster_and_shows_required_credential(self):
        other_cluster = copy.deepcopy(self.postgres)
        other_cluster.update(
            clusterIdentity="cluster-lab-0002", requestId="scheduled-other",
            recoveryPointId="point-other", runId="run-other",
        )
        self.store.publish(other_cluster, self.artifact)

        preview = select_recovery_point_preview(
            self.store, "cluster-lab-0001", "postgresql", "inventory", object_id="inventory-db-01"
        )

        self.assertEqual(preview["clusterIdentity"], "cluster-lab-0001")
        self.assertEqual(preview["recoveryPointId"], "point-01")
        self.assertEqual(preview["restoreLocation"], "new-isolated-target")
        self.assertEqual(preview["requiredCredentialRef"], "lab-key-v1")
        self.assertEqual(preview["availability"], "present-size-matches-unverified")

    def test_listing_filters_object_and_data_time_without_cross_cluster_matches(self):
        newer = copy.deepcopy(self.postgres)
        newer.update(
            requestId="scheduled-0004", recoveryPointId="point-04", runId="run-04",
            dataAt="2026-12-01T01:00:00Z", completedAt="2026-12-01T01:01:00Z",
        )
        self.store.publish(newer, self.artifact)
        previews = list_recovery_point_previews(
            self.store, "cluster-lab-0001", object_kind="postgresql",
            object_name="inventory", object_id="inventory-db-01",
            at_or_before="2026-11-29T01:00:00Z",
        )
        self.assertEqual([row["recoveryPointId"] for row in previews], ["point-01"])

    def test_availability_distinguishes_missing_size_mismatch_and_unreachable(self):
        del self.store.objects[self.artifact_key]
        preview = select_recovery_point_preview(
            self.store, "cluster-lab-0001", "postgresql", "inventory"
        )
        self.assertEqual(preview["availability"], "missing")

        self.store.objects[self.artifact_key] = b"wrong-size"
        preview = select_recovery_point_preview(
            self.store, "cluster-lab-0001", "postgresql", "inventory"
        )
        self.assertEqual(preview["availability"], "size-mismatch")

        from scripts.operations.protection.object_store import ObjectStoreError
        self.store.failure = ObjectStoreError(0, "unreachable")
        preview = select_recovery_point_preview(
            self.store, "cluster-lab-0001", "postgresql", "inventory"
        )
        self.assertEqual(preview["availability"], "unreachable")

    def test_native_longhorn_reference_is_never_claimed_as_checked_available(self):
        self.store.publish(self.pvc)
        previews = list_recovery_point_previews(
            self.store, "cluster-lab-0001", object_kind="persistentvolumeclaim"
        )
        self.assertEqual(len(previews), 1)
        self.assertEqual(previews[0]["availability"], "native-reference-unverified")
        self.assertIsNone(previews[0]["requiredCredentialRef"])

    def test_fetches_only_the_selected_published_longhorn_marker(self):
        self.store.publish(self.pvc)
        from scripts.operations.protection.recovery_catalog import fetch_native_longhorn_recovery_point
        point = fetch_native_longhorn_recovery_point(
            self.store, "cluster-lab-0001", self.pvc["recoveryPointId"])
        self.assertEqual(point, self.pvc)
        with self.assertRaises(OperationError):
            fetch_native_longhorn_recovery_point(self.store, "cluster-lab-0002",
                                                 self.pvc["recoveryPointId"])
        with self.assertRaises(OperationError):
            fetch_native_longhorn_recovery_point(self.store, "cluster-lab-0001", "point-01")

    def test_credential_rejection_and_unknown_cluster_are_not_silenced(self):
        from scripts.operations.protection.object_store import ObjectStoreError
        self.store.failure = ObjectStoreError(403, "credential-rejected")
        with self.assertRaises(OperationError) as caught:
            select_recovery_point_preview(
                self.store, "cluster-lab-0001", "postgresql", "inventory"
            )
        self.assertEqual(caught.exception.key, "ops.protection.s3_credentials")
        self.store.failure = ObjectStoreError(403, "clock-skew")
        with self.assertRaises(OperationError) as caught:
            select_recovery_point_preview(
                self.store, "cluster-lab-0001", "postgresql", "inventory"
            )
        self.assertEqual(caught.exception.key, "ops.protection.s3_clock_skew")
        self.store.failure = None
        with self.assertRaises(OperationError):
            list_recovery_point_previews(self.store, "")

    def test_fetch_verifies_exact_point_and_writes_private_new_file(self):
        from scripts.operations.protection.recovery_catalog import fetch_recovery_point
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            destination = Path(directory) / "selected.age"
            point, result = fetch_recovery_point(
                self.store, "cluster-lab-0001", "point-01", destination
            )
            self.assertEqual(point["recoveryPointId"], "point-01")
            self.assertEqual(result, destination)
            self.assertEqual(destination.read_bytes(), self.artifact)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(OperationError):
                fetch_recovery_point(
                    self.store, "cluster-lab-0002", "point-01", Path(directory) / "other.age"
                )
            with self.assertRaises(OperationError):
                fetch_recovery_point(
                    self.store, "cluster-lab-0001", "point-01", destination
                )


if __name__ == "__main__":
    unittest.main()
