# SPDX-License-Identifier: MIT
from copy import deepcopy
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.longhorn_restore_execution import LonghornPVCRestoreExecution
from scripts.operations.protection.longhorn_restore_request import read_restore_request
from scripts.operations.protection.longhorn_restore_workflow import (
    LonghornPVCRestoreWorkflow, confirmation_text,
)


POINT = {
    "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": "rp-volume-01",
    "clusterIdentity": "source-cluster-0001", "objectKind": "persistentvolumeclaim",
    "namespace": "app-data", "objectName": "database", "objectId": "pvc-uid-0001",
    "policyId": "nightly-pvc", "requestId": "nightly-2026-12-04", "runId": "run-0001",
    "targetId": "offsite-a", "parametersSha256": "a" * 64,
    "engineVersion": "longhorn-cr-v1beta2", "formatVersion": "atlas-longhorn-native-v1",
    "dataAt": "2026-12-04T02:00:00Z", "completedAt": "2026-12-04T02:01:00Z",
    "artifact": {"volumeName": "lh-source-volume", "backupId": "backup-a1"},
}
REQUEST = {
    "schemaVersion": "longhorn-pvc-restore-request/v1beta1",
    "clusterIdentity": "source-cluster-0001", "recoveryPointId": "rp-volume-01",
    "restoreRequestId": "restore-try-01", "catalogTargetId": "offsite-a",
    "restoreTargetId": "restore-cluster-b", "targetNamespace": "recovered",
    "targetPvcName": "database-copy", "storageClassName": "longhorn",
    "replicaCount": 2, "isolated": True,
}


class _Points:
    def __init__(self, point=None):
        self.point = deepcopy(point or POINT)
        self.calls = []

    def fetch(self, request):
        read_restore_request(request)
        self.calls.append(request)
        return deepcopy(self.point)


class _ExecutionPort:
    def __init__(self, outcome=None):
        self.outcome = outcome or {
            "schemaVersion": "restore-outcome/v1beta1",
            "clusterIdentity": POINT["clusterIdentity"], "objectKind": POINT["objectKind"],
            "objectId": POINT["objectId"], "namespace": POINT["namespace"],
            "objectName": POINT["objectName"], "policyId": POINT["policyId"],
            "restoreRequestId": REQUEST["restoreRequestId"], "restoreRunId": "restore-run-01",
            "recoveryPointId": POINT["recoveryPointId"],
            "targetId": REQUEST["restoreTargetId"], "startedAt": "2026-12-04T03:00:00Z",
            "endedAt": "2026-12-04T03:00:01Z", "status": "succeeded", "errorCode": None,
            "checks": [{"checkId": "file-content-match", "status": "passed", "evidenceId": "sha-01"},
                       {"checkId": "file-write", "status": "passed", "evidenceId": "write-01"}],
        }
        self.calls = []

    def execute(self, point, request):
        read_restore_request(request)
        self.calls.append((point, request))
        return deepcopy(self.outcome)


class LonghornRestoreWorkflowTest(unittest.TestCase):
    def test_confirmation_binds_source_point_restore_target_and_new_claim_before_fetch(self):
        points, execution = _Points(), _ExecutionPort()
        workflow = LonghornPVCRestoreWorkflow(points, execution)
        wrong = "RESTORE source-cluster-0001 rp-volume-01 VIA restore-cluster-b TO recovered/other"
        with self.assertRaises(OperationError):
            workflow.execute(REQUEST, wrong)
        self.assertEqual(points.calls, [])
        result = workflow.execute(REQUEST, confirmation_text(REQUEST))
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(points.calls), 1)
        self.assertEqual(len(execution.calls), 1)

    def test_selected_marker_identity_or_catalog_target_mismatch_stops_before_execution(self):
        wrong_point = deepcopy(POINT)
        wrong_point["targetId"] = "different-target"
        points, execution = _Points(wrong_point), _ExecutionPort()
        workflow = LonghornPVCRestoreWorkflow(points, execution)
        with self.assertRaises(OperationError):
            workflow.execute(REQUEST, confirmation_text(REQUEST))
        self.assertEqual(execution.calls, [])

    def test_public_request_keeps_catalog_target_separate_from_restore_target(self):
        request = read_restore_request(REQUEST)
        self.assertEqual((request.catalog_target_id, request.restore_target_id),
                         ("offsite-a", "restore-cluster-b"))


class _Outcomes:
    def __init__(self):
        self.records = []

    def write(self, value):
        self.records.append(deepcopy(value))
        return True


class _Engine:
    def __init__(self, result=None, error=None):
        self.result = result or {
            "schemaVersion": "longhorn-pvc-restore-result/v1beta1",
            "sourceClusterIdentity": POINT["clusterIdentity"],
            "targetClusterIdentity": "target-cluster-0002",
            "recoveryPointId": POINT["recoveryPointId"],
            "restoreRequestId": REQUEST["restoreRequestId"],
            "catalogTargetId": REQUEST["catalogTargetId"],
            "restoreTargetId": REQUEST["restoreTargetId"],
            "targetNamespace": REQUEST["targetNamespace"],
            "targetPvcName": REQUEST["targetPvcName"], "volumeName": "atlas-restore-a1",
            "pvName": "atlas-restore-a1-pv", "volumeSizeBytes": "1073741824",
            "volumeState": "detached", "claimPhase": "Bound",
        }
        self.error = error
        self.calls = []

    def preflight(self, point, request):
        self.calls.append("preflight")
        if self.error:
            raise self.error

    def restore(self, point, request, run_id):
        self.calls.append(("restore", run_id))
        return deepcopy(self.result)


class _Verifier:
    def verify(self, result, point, request):
        return [{"checkId": "file-content-match", "status": "passed", "evidenceId": "sha-01"},
                {"checkId": "file-write", "status": "passed", "evidenceId": "write-01"}]


class LonghornRestoreExecutionTest(unittest.TestCase):
    def setUp(self):
        self.outcomes = _Outcomes()
        self.engine = _Engine()
        self.execution = LonghornPVCRestoreExecution(
            self.engine, _Verifier(), self.outcomes,
            clock=iter(("2026-12-04T03:00:00Z", "2026-12-04T03:01:00Z")).__next__,
            run_id_factory=lambda: "restore-run-01")

    def test_running_precedes_side_effect_and_success_requires_both_content_checks(self):
        outcome = self.execution.execute(POINT, REQUEST)
        self.assertEqual([item["status"] for item in self.outcomes.records], ["running", "succeeded"])
        self.assertEqual(self.engine.calls[0], "preflight")
        self.assertEqual(outcome["checks"][0]["checkId"], "file-content-match")

    def test_preflight_failure_is_recorded_and_prevents_restore(self):
        self.engine.error = OperationError("ops.protection.longhorn_restore_target")
        outcome = self.execution.execute(POINT, REQUEST)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(self.engine.calls, ["preflight"])
        self.assertEqual([item["status"] for item in self.outcomes.records], ["running", "failed"])

    def test_result_identity_mismatch_cannot_become_success(self):
        self.engine.result["restoreTargetId"] = "other-target"
        outcome = self.execution.execute(POINT, REQUEST)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["errorCode"], "integrity-failed")


if __name__ == "__main__":
    unittest.main()
