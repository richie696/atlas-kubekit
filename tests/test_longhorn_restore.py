# SPDX-License-Identifier: MIT
from copy import deepcopy
import hashlib
import unittest

from scripts.operations.kube_labels import sha256_label
from scripts.operations.models import OperationError
from scripts.operations.protection.longhorn_restore import LonghornPVCRestoreEngine, read_restore_result


MANIFEST = {
    "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": "rp-volume-01",
    "clusterIdentity": "source-cluster-0001", "objectKind": "persistentvolumeclaim",
    "namespace": "app-data", "objectName": "database", "objectId": "pvc-uid-0001",
    "policyId": "nightly-pvc", "requestId": "request-0001", "runId": "run-0001",
    "targetId": "offsite-a", "parametersSha256": "a" * 64,
    "engineVersion": "longhorn-cr-v1beta2", "formatVersion": "atlas-longhorn-native-v1",
    "dataAt": "2026-12-04T02:00:00Z", "completedAt": "2026-12-04T02:01:00Z",
    "artifact": {"volumeName": "lh-source-volume", "backupId": "backup-a1"},
}
REQUEST = {
    "schemaVersion": "longhorn-pvc-restore-request/v1beta1",
    "clusterIdentity": "source-cluster-0001", "recoveryPointId": "rp-volume-01",
    "restoreRequestId": "restore-try-01", "catalogTargetId": "offsite-a",
    "restoreTargetId": "restore-cluster-b",
    "targetNamespace": "recovered", "targetPvcName": "database-copy",
    "storageClassName": "longhorn", "replicaCount": 2, "isolated": True,
}
BACKUP_URL = "s3://backup-bucket@us-east-1/?backup=backup-a1&volume=lh-source-volume"
SIZE = "1073741824"


class _Targets:
    def __init__(self, values=None):
        self.values = values or {"backupTargetName": "remote-a",
                                 "backupTargetUrlSha256": hashlib.sha256(
                                     b"s3://backupstore@region/").hexdigest()}
        self.calls = []

    def resolve(self, target_id, cluster_identity):
        self.calls.append((target_id, cluster_identity))
        return deepcopy(self.values)


class _RestoreTargets:
    def __init__(self, cluster_identity="target-cluster-0002"):
        self.cluster_identity = cluster_identity
        self.calls = []

    def resolve(self, restore_target_id):
        self.calls.append(restore_target_id)
        return {"restoreTargetId": restore_target_id,
                "clusterIdentity": self.cluster_identity}


class _Api:
    def __init__(self):
        self.current_cluster = "target-cluster-0002"
        self.objects = {
            ("namespace", "recovered", None): {
                "metadata": {"name": "recovered"}, "status": {"phase": "Active"}},
            ("backuptargets.longhorn.io", "remote-a", "longhorn-system"): {
                "metadata": {"name": "remote-a"},
                "spec": {"backupTargetURL": "s3://backupstore@region/"},
                "status": {"available": True}},
            ("storageclass", "longhorn", None): {
                "metadata": {"name": "longhorn"}, "provisioner": "driver.longhorn.io",
                "parameters": {"dataEngine": "v1"}},
        }
        self.objects[("backups.longhorn.io", "backup-a1", "longhorn-system")] = {
            "metadata": {"name": "backup-a1"},
            "status": {"state": "Completed", "backupTargetName": "remote-a",
                       "volumeName": "lh-source-volume", "url": BACKUP_URL,
                       "volumeSize": SIZE},
        }
        self.created = []
        self.volume_state = {"state": "detached", "restoreRequired": False,
                             "robustness": "healthy"}

    def cluster_identity(self):
        return self.current_cluster

    def get(self, kind, name=None, namespace=None, optional=False):
        if kind in ("backups.longhorn.io", "volumes.longhorn.io") and name is None:
            return {"items": [deepcopy(value) for (item_kind, _name, _ns), value in self.objects.items()
                              if item_kind == kind]}
        value = self.objects.get((kind, name, namespace))
        if value is None:
            if optional:
                return None
            raise OperationError("ops.change.kubernetes")
        return deepcopy(value)

    def create_required(self, value):
        result = deepcopy(value)
        if value["kind"] == "Volume":
            result["status"] = deepcopy(self.volume_state)
            kind, namespace = "volumes.longhorn.io", "longhorn-system"
        elif value["kind"] == "PersistentVolume":
            result["status"] = {"phase": "Available"}
            kind, namespace = "persistentvolume", None
        elif value["kind"] == "PersistentVolumeClaim":
            result["status"] = {"phase": "Bound"}
            kind, namespace = "persistentvolumeclaim", value["metadata"]["namespace"]
        else:
            raise AssertionError(value["kind"])
        self.objects[(kind, value["metadata"]["name"], namespace)] = result
        self.created.append(deepcopy(value))
        return deepcopy(result)


class LonghornRestoreTest(unittest.TestCase):
    def setUp(self):
        self.api = _Api()
        self.targets = _Targets()
        self.restore_targets = _RestoreTargets()
        self.engine = LonghornPVCRestoreEngine(self.api, self.restore_targets, self.targets,
                                               sleep=lambda _seconds: None)

    def test_restores_to_new_volume_pv_and_pvc_using_exact_backup_bytes(self):
        result = self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual([row["kind"] for row in self.api.created],
                         ["Volume", "PersistentVolume", "PersistentVolumeClaim"])
        volume, pv, pvc = self.api.created
        identity_label = volume["metadata"]["labels"]["atlas-kubekit.io/restore-request"]
        self.assertRegex(identity_label, r"^[a-z2-7]{52}$")
        self.assertEqual(volume["metadata"]["name"], "atlas-restore-" + identity_label[:26])
        self.assertEqual(len(volume["metadata"]["name"]), 40)
        self.assertEqual(pv["metadata"]["labels"], volume["metadata"]["labels"])
        self.assertEqual(pvc["metadata"]["labels"], volume["metadata"]["labels"])
        self.assertEqual(volume["spec"]["fromBackup"], BACKUP_URL)
        self.assertEqual(volume["spec"]["size"], SIZE)
        self.assertEqual(pv["spec"]["capacity"]["storage"], SIZE)
        self.assertEqual(pv["spec"]["persistentVolumeReclaimPolicy"], "Retain")
        self.assertEqual(pvc["spec"]["volumeName"], pv["metadata"]["name"])
        self.assertEqual(result["claimPhase"], "Bound")
        self.assertEqual(result["volumeState"], "detached")
        self.assertEqual(result["sourceClusterIdentity"], "source-cluster-0001")
        self.assertEqual(result["targetClusterIdentity"], "target-cluster-0002")
        self.assertEqual(result["volumeSizeBytes"], SIZE)
        self.assertEqual(self.restore_targets.calls, ["restore-cluster-b"])
        self.assertEqual(self.targets.calls, [("offsite-a", "target-cluster-0002")])
        self.assertNotIn(BACKUP_URL, str(result))

    def test_restore_result_contract_rejects_private_url_and_unverified_states(self):
        result = self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        for invalid in (dict(result, backupUrl=BACKUP_URL),
                        dict(result, claimPhase="Pending"),
                        dict(result, volumeSizeBytes=0)):
            with self.subTest(invalid=invalid), self.assertRaises(OperationError):
                read_restore_result(invalid)

    def test_same_request_replay_reuses_all_three_resources(self):
        first = self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        second = self.engine.restore(MANIFEST, REQUEST, "run-restore-02")
        self.assertEqual(first, second)
        self.assertEqual(len(self.api.created), 3)

    def test_prevents_duplicate_after_an_earlier_admission_name_rewrite(self):
        plan = self.engine.preflight(MANIFEST, REQUEST)
        old_name = "atlas-restore-567ae599526f16a46-a3d1d5f7"
        self.api.objects[("volumes.longhorn.io", old_name, "longhorn-system")] = {
            "metadata": {"name": old_name, "labels": {
                "atlas-kubekit.io/restore-owner": "atlas-kubekit",
                "atlas-kubekit.io/restore-request": sha256_label(plan.request_digest),
            }},
        }
        with self.assertRaisesRegex(OperationError, "longhorn_restore_conflict"):
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(self.api.created, [])

    def test_restore_target_binding_must_match_the_selected_kubeconfig_cluster(self):
        self.restore_targets.cluster_identity = "different-cluster-0003"
        with self.assertRaises(OperationError):
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(self.targets.calls, [])
        self.assertEqual(self.api.created, [])

    def test_same_cluster_restore_is_rejected_before_writes(self):
        self.api.current_cluster = MANIFEST["clusterIdentity"]
        with self.assertRaises(OperationError):
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(self.api.created, [])

    def test_unavailable_or_url_drifted_target_fails_before_volume_creation(self):
        for target in (dict(self.api.objects[("backuptargets.longhorn.io", "remote-a", "longhorn-system")],
                            status={"available": False}),
                       dict(self.api.objects[("backuptargets.longhorn.io", "remote-a", "longhorn-system")],
                            spec={"backupTargetURL": "s3://changed/"})):
            with self.subTest(target=target):
                self.api.objects[("backuptargets.longhorn.io", "remote-a", "longhorn-system")] = target
                with self.assertRaises(OperationError):
                    self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
                self.assertEqual(self.api.created, [])
                self.api = _Api()
                self.engine = LonghornPVCRestoreEngine(self.api, self.restore_targets,
                                                       self.targets, sleep=lambda _seconds: None)

    def test_missing_duplicate_or_mismatched_backup_cr_fails_before_writes(self):
        cases = [[], [dict(self.api.objects[("backups.longhorn.io", "backup-a1", "longhorn-system")]),
                      dict(self.api.objects[("backups.longhorn.io", "backup-a1", "longhorn-system")])]]
        wrong = deepcopy(self.api.objects[("backups.longhorn.io", "backup-a1", "longhorn-system")])
        wrong["status"]["url"] = BACKUP_URL.replace("backup-a1", "other")
        cases.append([wrong])
        for backups in cases:
            with self.subTest(count=len(backups)):
                self.api.objects = {key: value for key, value in self.api.objects.items()
                                    if key[0] != "backups.longhorn.io"}
                for index, backup in enumerate(backups):
                    self.api.objects[("backups.longhorn.io", f"backup-{index}", "longhorn-system")] = backup
                with self.assertRaises(OperationError):
                    self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
                self.assertEqual(self.api.created, [])

    def test_incomplete_backup_metadata_fails_before_creating_target_volume(self):
        backup_key = ("backups.longhorn.io", "backup-a1", "longhorn-system")
        for field, value in (("state", "InProgress"), ("volumeSize", "0"),
                             ("backupTargetName", "other-target"),
                             ("volumeName", "other-volume")):
            self.api.objects[backup_key]["status"][field] = value
            with self.subTest(field=field), self.assertRaises(OperationError):
                self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
            self.assertEqual(self.api.created, [])
            self.api = _Api()
            self.engine = LonghornPVCRestoreEngine(self.api, self.restore_targets,
                                                   self.targets, sleep=lambda _seconds: None)

    def test_inactive_target_namespace_is_rejected_before_restore_side_effects(self):
        self.api.objects[("namespace", "recovered", None)]["status"]["phase"] = "Terminating"
        with self.assertRaises(OperationError):
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(self.api.created, [])

    def test_preexisting_foreign_volume_or_pv_is_not_adopted(self):
        plan = self.engine.preflight(MANIFEST, REQUEST)
        for kind, name, namespace in (("volumes.longhorn.io", plan.volume_name, "longhorn-system"),
                                      ("persistentvolume", plan.pv_name, None)):
            self.api.objects[(kind, name, namespace)] = {
                "metadata": {"name": name, "labels": {"atlas-kubekit.io/restore-owner": "other"}},
                "spec": {}}
            with self.subTest(kind=kind), self.assertRaises(OperationError):
                self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
            self.assertEqual(self.api.created, [])
            self.api.objects.pop((kind, name, namespace))

    def test_only_longhorn_v1_storage_class_is_accepted(self):
        for provisioner, parameters in (("other.csi", {"dataEngine": "v1"}),
                                        ("driver.longhorn.io", {"dataEngine": "v2"})):
            self.api.objects[("storageclass", "longhorn", None)]["provisioner"] = provisioner
            self.api.objects[("storageclass", "longhorn", None)]["parameters"] = parameters
            with self.subTest(provisioner=provisioner, parameters=parameters), self.assertRaises(OperationError):
                self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
            self.assertEqual(self.api.created, [])
            self.api = _Api()
            self.engine = LonghornPVCRestoreEngine(self.api, self.restore_targets,
                                                   self.targets, sleep=lambda _seconds: None)

    def test_foreign_preexisting_target_name_is_not_overwritten(self):
        self.api.objects[("persistentvolumeclaim", "database-copy", "recovered")] = {
            "metadata": {"name": "database-copy", "namespace": "recovered"}, "spec": {}}
        with self.assertRaises(OperationError):
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(self.api.created, [])

    def test_tampered_owned_pv_is_rejected_without_replacement(self):
        self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        pv = self.api.objects[("persistentvolume", self.api.created[1]["metadata"]["name"], None)]
        pv["spec"]["persistentVolumeReclaimPolicy"] = "Delete"
        with self.assertRaises(OperationError):
            self.engine.restore(MANIFEST, REQUEST, "run-restore-02")
        self.assertEqual(len(self.api.created), 3)

    def test_pending_volume_timeout_retains_only_volume_for_same_request_retry(self):
        self.api.volume_state = {"state": "attached", "restoreRequired": True,
                                 "robustness": "unknown"}
        ticks = iter((0, 2))
        self.engine = LonghornPVCRestoreEngine(self.api, self.restore_targets, self.targets, timeout_seconds=1,
                                               monotonic=lambda: next(ticks), sleep=lambda _seconds: None)
        with self.assertRaises(OperationError) as raised:
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_restore_timeout")
        self.assertEqual([row["kind"] for row in self.api.created], ["Volume"])
        self.api.volume_state = {"state": "detached", "restoreRequired": False,
                                 "robustness": "healthy"}
        volume_key = ("volumes.longhorn.io", self.api.created[0]["metadata"]["name"], "longhorn-system")
        self.api.objects[volume_key]["status"] = deepcopy(self.api.volume_state)
        self.engine = LonghornPVCRestoreEngine(self.api, self.restore_targets,
                                               self.targets, sleep=lambda _seconds: None)
        self.engine.restore(MANIFEST, REQUEST, "run-restore-02")
        self.assertEqual([row["kind"] for row in self.api.created],
                         ["Volume", "PersistentVolume", "PersistentVolumeClaim"])

    def test_failed_volume_state_never_creates_pv_or_pvc(self):
        self.api.volume_state = {"state": "error", "restoreRequired": True, "robustness": "faulted"}
        with self.assertRaises(OperationError) as raised:
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(raised.exception.key, "ops.protection.longhorn_restore_failed")
        self.assertEqual([row["kind"] for row in self.api.created], ["Volume"])

    def test_accepts_real_detached_restore_state_after_live_health_is_cleared(self):
        self.api.volume_state = {
            "state": "detached", "robustness": "unknown", "restoreInitiated": True,
            "restoreRequired": False, "conditions": [
                {"type": "Restore", "status": "False"}, {"type": "Scheduled", "status": "True"},
            ],
        }
        result = self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual(result["claimPhase"], "Bound")

    def test_detached_unknown_volume_without_completed_restore_cannot_bind(self):
        self.api.volume_state = {
            "state": "detached", "robustness": "unknown", "restoreInitiated": True,
            "restoreRequired": False, "conditions": [{"type": "Scheduled", "status": "True"}],
        }
        ticks = iter((0, 2))
        self.engine = LonghornPVCRestoreEngine(self.api, self.restore_targets, self.targets,
                                               timeout_seconds=1, monotonic=lambda: next(ticks))
        with self.assertRaisesRegex(OperationError, "longhorn_restore_timeout"):
            self.engine.restore(MANIFEST, REQUEST, "run-restore-01")
        self.assertEqual([row["kind"] for row in self.api.created], ["Volume"])


if __name__ == "__main__":
    unittest.main()
