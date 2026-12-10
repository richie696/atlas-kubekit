# SPDX-License-Identifier: MIT
from copy import deepcopy
from datetime import datetime, timezone
import base64
import hashlib
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.longhorn_backup import (
    ENGINE_VERSION, FORMAT_VERSION, LABEL_KEY, LonghornPVCBackupEngine,
    parameters_sha256, _timestamp,
)


REQUEST = {
    "clusterIdentity": "cluster-lab-0001", "policyId": "nightly-pvc",
    "requestId": "nightly-2026-12-04", "objectKind": "persistentvolumeclaim",
    "objectId": "pvc-uid-0001", "namespace": "app-data", "objectName": "database",
    "targetId": "offsite-a", "parametersSha256": parameters_sha256("offsite-a", "pvc-uid-0001"),
    "engineVersion": ENGINE_VERSION, "formatVersion": FORMAT_VERSION,
}
NOW = "2026-12-04T02:00:00Z"


class _Targets:
    def __init__(self, name="remote-a"):
        self.name = name
        self.calls = []

    def resolve(self, target_id, cluster_identity):
        self.calls.append((target_id, cluster_identity))
        return {"backupTargetName": self.name,
                "backupTargetUrlSha256": hashlib.sha256(b"s3://redacted-target").hexdigest()}


class _Api:
    def __init__(self):
        self.objects = {
            ("persistentvolumeclaim", "database", "app-data"): {
                "metadata": {"name": "database", "uid": "pvc-uid-0001"},
                "spec": {"volumeName": "pvc-longhorn-pv"}, "status": {"phase": "Bound"}},
            ("persistentvolume", "pvc-longhorn-pv", None): {
                "spec": {"claimRef": {"uid": "pvc-uid-0001", "namespace": "app-data", "name": "database"},
                         "csi": {"driver": "driver.longhorn.io", "volumeHandle": "lh-volume-01"}}},
            ("volumes.longhorn.io", "lh-volume-01", "longhorn-system"): {
                "metadata": {"name": "lh-volume-01"}, "spec": {"backupTargetName": "remote-a"}},
            ("backuptargets.longhorn.io", "remote-a", "longhorn-system"): {
                "metadata": {"name": "remote-a"}, "spec": {"backupTargetURL": "s3://redacted-target"},
                "status": {"available": True}},
        }
        self.created = []
        self.backup_state = "Completed"
        self.snapshot_ready = True

    def cluster_identity(self):
        return "cluster-lab-0001"

    def get(self, kind, name, namespace, optional=False):
        item = self.objects.get((kind, name, namespace))
        if item is None and not optional:
            raise OperationError("ops.change.kubernetes")
        return deepcopy(item)

    def create_required(self, value):
        result = deepcopy(value)
        kind = {"Snapshot": "snapshots.longhorn.io", "Backup": "backups.longhorn.io"}[value["kind"]]
        labels = value["metadata"]["labels"]
        if value["kind"] == "Snapshot":
            result["status"] = {"readyToUse": self.snapshot_ready, "creationTime": NOW}
        else:
            result["status"] = {
                "state": self.backup_state, "volumeName": "lh-volume-01",
                "backupTargetName": "remote-a", "snapshotName": value["spec"]["snapshotName"],
                "volumeSize": "1073741824",
                "url": "s3://backup-bucket@us-east-1/?backup=backup-a1&volume=lh-volume-01",
                "snapshotCreatedAt": NOW, "backupCreatedAt": "2026-12-04T02:01:00Z",
                "lastSyncedAt": "2026-12-04T02:01:03Z",
            }
        self.objects[(kind, value["metadata"]["name"], "longhorn-system")] = result
        self.created.append(deepcopy(value))
        return deepcopy(result)


class LonghornBackupTest(unittest.TestCase):
    def setUp(self):
        self.api = _Api()
        self.targets = _Targets()
        self.engine = LonghornPVCBackupEngine(
            self.api, self.targets, clock=lambda: datetime(2026, 12, 4, 2, 2, tzinfo=timezone.utc))

    def test_longhorn_rfc3339_nanoseconds_are_normalized_to_manifest_precision(self):
        self.assertEqual(_timestamp("2026-12-04T02:00:00.123456789Z"),
                         "2026-12-04T02:00:00.123456Z")

    def test_official_backup_url_query_binds_backup_id_to_the_requested_volume(self):
        from scripts.operations.protection.longhorn_backup_url import backup_id
        self.assertEqual(backup_id(
            "s3://bucket@us-east-1/?backup=backup-a1&volume=lh-volume-01", "lh-volume-01"),
            "backup-a1")
        for url in (
            "s3://bucket@us-east-1/?backup=backup-a1&volume=other-volume",
            "s3://bucket@us-east-1/?backup=backup-a1&backup=backup-a2&volume=lh-volume-01",
            "s3://bucket/path/backup-a1",
        ):
            with self.subTest(url=url), self.assertRaises(OperationError):
                backup_id(url, "lh-volume-01")

    def test_creates_one_snapshot_and_backup_then_returns_only_native_reference(self):
        point, artifact = self.engine.execute(REQUEST, "run-0001")
        self.assertEqual([item["kind"] for item in self.api.created], ["Snapshot", "Backup"])
        self.assertEqual(point["artifact"], {"volumeName": "lh-volume-01", "backupId": "backup-a1"})
        self.assertEqual(point["dataAt"], "2026-12-04T02:00:00.000000Z")
        self.assertEqual(artifact, {"volumeSize": 1073741824, "backupTargetName": "remote-a"})
        self.assertNotIn("backup-bucket", str(point))
        label = self.api.created[0]["metadata"]["labels"][LABEL_KEY]
        self.assertRegex(label, r"^[a-z2-7]{52}$")
        self.assertEqual(label, self.api.created[1]["metadata"]["labels"][LABEL_KEY])
        decoded = base64.b32decode(label.upper() + "====").hex()
        self.assertEqual(self.api.created[0]["metadata"]["name"], "atlas-snap-" + decoded[:40])

    def test_replay_reuses_the_same_deterministic_longhorn_resources(self):
        self.engine.execute(REQUEST, "run-0001")
        self.engine.execute(REQUEST, "run-0002")
        self.assertEqual([item["kind"] for item in self.api.created], ["Snapshot", "Backup"])

    def test_uses_earliest_reported_snapshot_time_and_validates_backup_chronology(self):
        for remote_time, expected in (("2026-12-04T02:00:08Z", "2026-12-04T02:00:00.000000Z"),
                                      ("2026-12-04T01:59:52Z", "2026-12-04T01:59:52.000000Z"),
                                      ("2026-12-04T02:01:08Z", None)):
            with self.subTest(remote_time=remote_time):
                self.setUp()

                def create(manifest):
                    value = _Api.create_required(self.api, manifest)
                    if manifest["kind"] == "Backup":
                        value["status"]["snapshotCreatedAt"] = remote_time
                        key = ("backups.longhorn.io", manifest["metadata"]["name"], "longhorn-system")
                        self.api.objects[key] = value
                    return value

                self.api.create_required = create
                if expected is None:
                    with self.assertRaises(OperationError) as raised:
                        self.engine.execute(REQUEST, "run-0001")
                    self.assertEqual(raised.exception.key, "ops.protection.longhorn_integrity")
                else:
                    point, _ = self.engine.execute(REQUEST, "run-0001")
                    self.assertEqual(point["dataAt"], expected)

    def test_waits_for_remote_metadata_after_the_engine_reports_completed(self):
        actual_get = self.api.get
        interim = iter(("New", "Pending", "Completed"))
        sleeps = []

        def get(kind, name, namespace, optional=False):
            value = actual_get(kind, name, namespace, optional)
            if kind == "backups.longhorn.io" and value is not None:
                state = next(interim, None)
                if state is not None:
                    value["status"] = {"state": state, "progress": 100 if state == "Completed" else 0}
            return value

        self.api.get = get
        self.engine.sleep = sleeps.append
        point, _ = self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(sleeps, [2, 2, 2])
        self.assertEqual(point["artifact"]["backupId"], "backup-a1")

    def test_recreated_pvc_uid_is_rejected_before_any_longhorn_write(self):
        self.api.objects[("persistentvolumeclaim", "database", "app-data")]["metadata"]["uid"] = "replacement-uid"
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_source")
        self.assertEqual(self.api.created, [])

    def test_kubernetes_context_must_match_request_cluster_before_reading_pvc(self):
        self.api.cluster_identity = lambda: "another-cluster"
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_source")
        self.assertEqual(self.api.created, [])

    def test_non_longhorn_pv_and_claim_reference_mismatch_are_rejected(self):
        pv = self.api.objects[("persistentvolume", "pvc-longhorn-pv", None)]
        pv["spec"]["csi"]["driver"] = "other.csi.driver"
        with self.assertRaises(OperationError):
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(self.api.created, [])

    def test_registered_target_and_volume_binding_must_match(self):
        self.targets.name = "wrong-target"
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_target")
        self.assertEqual(self.api.created, [])

    def test_unavailable_longhorn_backup_target_is_rejected_before_cr_creation(self):
        self.api.objects[("backuptargets.longhorn.io", "remote-a", "longhorn-system")]["status"]["available"] = False
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_target")
        self.assertEqual(self.api.created, [])

    def test_backup_target_url_drift_is_rejected_without_writing_resources(self):
        self.api.objects[("backuptargets.longhorn.io", "remote-a", "longhorn-system")]["spec"]["backupTargetURL"] = "s3://different-target"
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_target")
        self.assertEqual(self.api.created, [])

    def test_backup_error_never_returns_a_recovery_point_and_keeps_resources(self):
        self.api.backup_state = "Error"
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_failed")
        self.assertEqual(len(self.api.created), 2)

    def test_snapshot_timeout_retains_snapshot_and_does_not_start_backup(self):
        self.api.snapshot_ready = False
        ticks = iter((0, 2))
        engine = LonghornPVCBackupEngine(self.api, self.targets, timeout_seconds=1,
                                         monotonic=lambda: next(ticks), sleep=lambda _seconds: None)
        with self.assertRaises(OperationError) as raised:
            engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_timeout")
        self.assertEqual([item["kind"] for item in self.api.created], ["Snapshot"])

    def test_backup_timeout_retains_completed_snapshot_and_pending_backup(self):
        self.api.backup_state = "InProgress"
        ticks = iter((0, 0, 2))
        engine = LonghornPVCBackupEngine(self.api, self.targets, timeout_seconds=1,
                                         monotonic=lambda: next(ticks), sleep=lambda _seconds: None)
        with self.assertRaises(OperationError) as raised:
            engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_timeout")
        self.assertEqual([item["kind"] for item in self.api.created], ["Snapshot", "Backup"])

    def test_completed_but_incomplete_remote_status_is_rejected(self):
        self.api.create_required = self._create_missing_url
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_integrity")

    def _create_missing_url(self, value):
        result = _Api.create_required(self.api, value)
        if value["kind"] == "Backup":
            result["status"]["url"] = ""
            self.api.objects[("backups.longhorn.io", value["metadata"]["name"], "longhorn-system")] = result
        return result

    def test_existing_resource_with_different_request_digest_is_rejected(self):
        from scripts.operations.protection.longhorn_backup import _resource_names
        snapshot_name, _backup_name, _digest = _resource_names(REQUEST)
        self.api.objects[("snapshots.longhorn.io", snapshot_name, "longhorn-system")] = {
            "metadata": {"name": snapshot_name, "labels": {LABEL_KEY: "0" * 64}},
            "spec": {"volume": "lh-volume-01"}}
        with self.assertRaises(OperationError) as raised:
            self.engine.execute(REQUEST, "run-0001")
        self.assertEqual(raised.exception.key, "ops.protection.request_conflict")
        self.assertEqual(self.api.created, [])


if __name__ == "__main__":
    unittest.main()
