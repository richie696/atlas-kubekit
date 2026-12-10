# SPDX-License-Identifier: MIT
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.commands import longhorn_restore
from scripts.operations.protection.longhorn_restore_workflow import confirmation_text


REQUEST = {
    "schemaVersion": "longhorn-pvc-restore-request/v1beta1",
    "clusterIdentity": "source-cluster-0001", "recoveryPointId": "rp-volume-01",
    "restoreRequestId": "restore-try-01", "catalogTargetId": "offsite-a",
    "restoreTargetId": "restore-cluster-b", "targetNamespace": "recovered",
    "targetPvcName": "database-copy", "storageClassName": "longhorn",
    "replicaCount": 2, "isolated": True,
}


class _Workflow:
    def __init__(self):
        self.calls = []

    def execute(self, request, confirmation):
        self.calls.append((request, confirmation))
        return {"schemaVersion": "restore-outcome/v1beta1",
                "restoreRequestId": request["restoreRequestId"],
                "restoreRunId": "restore-run-01", "recoveryPointId": "rp-volume-01",
                "targetId": "restore-cluster-b", "status": "succeeded", "errorCode": None,
                "checks": [{"checkId": "file-content-match", "status": "passed"},
                           {"checkId": "file-write", "status": "passed"}]}


class LonghornRestoreCommandTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.request_file = Path(self.temp.name) / "request.json"
        self.request_file.write_text(json.dumps(REQUEST), encoding="utf-8")
        self.args = SimpleNamespace(
            longhorn_restore_request_file=str(self.request_file),
            longhorn_restore_s3_target_id="offsite-a",
            longhorn_restore_confirmation=confirmation_text(REQUEST),
            profile_dir=str(Path(self.temp.name) / "profiles"),
            protection_artifact_dir=str(Path(self.temp.name) / "artifacts"),
            protection_history_dir=str(Path(self.temp.name) / "history"),
            kubeconfig="/tmp/kubeconfig", control_target=None, ssh_identity=None, ssh_config=None)
        self.workflow = _Workflow()

    def tearDown(self):
        self.temp.cleanup()

    def _patches(self):
        profile = SimpleNamespace(create_for_target=lambda target_id: object())
        target = {"restoreTargetId": REQUEST["restoreTargetId"],
                  "clusterIdentity": "target-cluster-0002"}
        preview = {"clusterIdentity": REQUEST["clusterIdentity"], "objectId": "pvc-uid-01",
                   "namespace": "app", "objectName": "data",
                   "recoveryPointId": REQUEST["recoveryPointId"], "dataAt": "2026-12-04T02:00:00Z",
                   "availability": "present-size-matches-unverified"}
        return (
            patch.object(longhorn_restore, "ProtectedReferenceStore", return_value=profile),
            patch.object(longhorn_restore.LonghornRestoreClusterRegistry, "resolve", return_value=target),
            patch.object(longhorn_restore.LonghornRestoreVerificationStore, "resolve", return_value={}),
            patch.object(longhorn_restore, "list_recovery_point_previews", return_value=(preview,)),
        )

    def test_preview_requires_exact_confirmation_then_runs_registered_target_workflow(self):
        output = StringIO()
        patches = self._patches()
        with patches[0], patches[1], patches[2], patches[3], redirect_stdout(output):
            status = longhorn_restore.perform(
                self.args, lambda key: key,
                workflow_factory=lambda **kwargs: self.workflow)
        self.assertEqual(status, 0)
        self.assertIn('"restoreTargetId": "restore-cluster-b"', output.getvalue())
        self.assertEqual(self.workflow.calls[0][0], REQUEST)

    def test_wrong_confirmation_stops_before_workflow_construction(self):
        self.args.longhorn_restore_confirmation = "RESTORE wrong target"
        patches = self._patches()
        built = []
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(OperationError):
                longhorn_restore.perform(self.args, lambda key: key,
                    workflow_factory=lambda **kwargs: built.append(kwargs))
        self.assertEqual(built, [])

    def test_missing_known_content_rule_stops_before_catalog_reads(self):
        patches = self._patches()
        with patches[0], patches[1], \
                patch.object(longhorn_restore.LonghornRestoreVerificationStore, "resolve",
                             side_effect=OperationError("ops.protection.reference_missing")), \
                patch.object(longhorn_restore, "list_recovery_point_previews") as previews:
            with self.assertRaises(OperationError):
                longhorn_restore.perform(self.args, lambda key: key,
                                         workflow_factory=lambda **kwargs: self.workflow)
        previews.assert_not_called()


if __name__ == "__main__":
    unittest.main()
