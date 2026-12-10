# SPDX-License-Identifier: MIT
from contextlib import contextmanager
import json
from pathlib import Path
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_workflow import (
    ControlPlaneRestoreWorkflow, confirmation_text,
)


ROOT = Path(__file__).resolve().parents[1]


class ArtifactFetcher:
    def __init__(self):
        self.manifest = json.loads((ROOT / "examples/recovery-point-manifests.json").read_text())[1]
        self.calls = []
        self.closed = False

    @contextmanager
    def fetch(self, request):
        self.calls.append(dict(request))
        try:
            yield self.manifest, Path("/private/verified/payload.tar.age")
        finally:
            self.closed = True


class RestoreExecutor:
    def __init__(self):
        self.calls = []
        self.target_override = None

    def execute(self, manifest, artifact_path, *, restore_request_id, restore_target_id):
        self.calls.append((manifest, artifact_path, restore_request_id, restore_target_id))
        return {
            "schemaVersion": "restore-outcome/v1beta1",
            "clusterIdentity": manifest["clusterIdentity"], "objectKind": "control-plane",
            "objectId": manifest["objectId"], "namespace": None,
            "objectName": manifest["objectName"], "policyId": manifest["policyId"],
            "restoreRequestId": restore_request_id, "restoreRunId": "restore-run-cp-01",
            "recoveryPointId": manifest["recoveryPointId"],
            "targetId": self.target_override or restore_target_id,
            "startedAt": "2026-12-01T02:00:00Z", "endedAt": "2026-12-01T02:01:00Z",
            "status": "succeeded", "errorCode": None,
            "checks": [
                {"checkId": "target-api-readable", "status": "passed", "evidenceId": "api-read"},
                {"checkId": "target-api-write", "status": "passed", "evidenceId": "api-write"},
            ],
        }


class ControlPlaneRestoreWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.request = {
            "schemaVersion": "control-plane-restore-request/v1beta1",
            "clusterIdentity": "cluster-lab-0001", "recoveryPointId": "point-02",
            "restoreRequestId": "restore-cp-01", "restoreTargetId": "cp-dr-isolated-01",
        }
        self.fetcher = ArtifactFetcher()
        self.executor = RestoreExecutor()
        self.workflow = ControlPlaneRestoreWorkflow(self.fetcher, self.executor)

    def test_confirmation_binds_source_point_and_destination_before_fetch(self):
        self.assertEqual(confirmation_text(self.request),
                         "RESTORE cluster-lab-0001 point-02 TO cp-dr-isolated-01")
        with self.assertRaises(OperationError):
            self.workflow.execute(self.request, "RESTORE cluster-lab-0001 point-02")
        self.assertEqual(self.fetcher.calls, [])
        self.assertEqual(self.executor.calls, [])

    def test_exact_point_is_delegated_and_outcome_identity_is_checked(self):
        result = self.workflow.execute(self.request, confirmation_text(self.request))
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(self.fetcher.closed)
        self.assertEqual(self.executor.calls[0][1:],
                         (Path("/private/verified/payload.tar.age"), "restore-cp-01",
                          "cp-dr-isolated-01"))
        self.executor.target_override = "other-target"
        with self.assertRaises(OperationError):
            self.workflow.execute(self.request, confirmation_text(self.request))

    def test_manifest_mismatch_is_rejected_before_execution(self):
        self.fetcher.manifest = {**self.fetcher.manifest, "clusterIdentity": "cluster-lab-0002"}
        with self.assertRaises(OperationError):
            self.workflow.execute(self.request, confirmation_text(self.request))
        self.assertEqual(self.executor.calls, [])
        self.assertTrue(self.fetcher.closed)


if __name__ == "__main__":
    unittest.main()
