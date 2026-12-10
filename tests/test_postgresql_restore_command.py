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
from scripts.operations.commands import postgresql_restore
from scripts.operations.protection.postgresql_restore_workflow import confirmation_text


REQUEST = {
    "schemaVersion": "postgresql-restore-request/v1beta1",
    "clusterIdentity": "cluster-lab-0001",
    "recoveryPointId": "rp-example-0001",
    "restoreRequestId": "restore-example-0001",
    "restoreTargetId": "pg-dr-isolated",
    "targetDatabase": "inventory_restore",
}


class Workflow:
    def __init__(self):
        self.calls = []

    def execute(self, request, confirmation):
        self.calls.append((request, confirmation))
        return {
            "schemaVersion": "restore-outcome/v1beta1",
            "restoreRequestId": request["restoreRequestId"],
            "restoreRunId": "restore-run-test-0001",
            "recoveryPointId": request["recoveryPointId"],
            "targetId": request["restoreTargetId"],
            "status": "succeeded", "errorCode": None,
            "checks": [{"checkId": "database-write", "status": "passed",
                        "evidenceId": "committed-write-readback"}],
        }


class PostgreSQLRestoreCommandTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.request_file = Path(self.temp.name) / "request.json"
        self.request_file.write_text(json.dumps(REQUEST), encoding="utf-8")
        self.args = SimpleNamespace(
            postgresql_restore_request_file=str(self.request_file),
            postgresql_restore_s3_target_id="s3-dr-01",
            profile_dir=str(Path(self.temp.name) / "profiles"),
            protection_artifact_dir=str(Path(self.temp.name) / "artifacts"),
            protection_history_dir=str(Path(self.temp.name) / "history"),
            postgresql_restore_confirmation=confirmation_text(REQUEST),
        )
        self.workflow = Workflow()

    def tearDown(self):
        self.temp.cleanup()

    def _patches(self):
        target = SimpleNamespace(restore_target_id="pg-dr-isolated", isolated=True)
        store = SimpleNamespace(create_for_target=lambda target_id: object())
        preview = {
            "clusterIdentity": REQUEST["clusterIdentity"],
            "objectId": "inventory-db-01", "namespace": None,
            "objectName": "inventory", "recoveryPointId": REQUEST["recoveryPointId"],
            "dataAt": "2026-12-04T12:00:00Z",
            "availability": "present-size-matches-unverified",
        }
        return (
            patch.object(postgresql_restore, "ProtectedReferenceStore", return_value=store),
            patch.object(postgresql_restore.PostgreSQLRestoreTargetStore, "resolve", return_value=target),
            patch.object(postgresql_restore.PostgreSQLRestoreVerificationStore, "resolve", return_value={}),
            patch.object(postgresql_restore, "list_recovery_point_previews", return_value=(preview,)),
        )

    def test_prints_scoped_preview_then_executes_registered_workflow(self):
        output = StringIO()
        with self._patches()[0], self._patches()[1], self._patches()[2], self._patches()[3], \
                redirect_stdout(output):
            result = postgresql_restore.perform(
                self.args, lambda key: key, workflow_factory=lambda **kwargs: self.workflow)
        self.assertEqual(result, 0)
        payload = output.getvalue()
        self.assertIn('"restoreTargetId": "pg-dr-isolated"', payload)
        self.assertIn('"availability": "present-size-matches-unverified"', payload)
        self.assertEqual(self.workflow.calls, [(REQUEST, confirmation_text(REQUEST))])

    def test_wrong_confirmation_never_constructs_or_runs_workflow(self):
        self.args.postgresql_restore_confirmation = "RESTORE another target"
        built = []
        with self._patches()[0], self._patches()[1], self._patches()[2], self._patches()[3]:
            with self.assertRaises(OperationError):
                postgresql_restore.perform(
                    self.args, lambda key: key,
                    workflow_factory=lambda **kwargs: built.append(kwargs))
        self.assertEqual(built, [])

    def test_missing_verification_rules_stop_before_s3_preview(self):
        with self._patches()[0], self._patches()[1], \
                patch.object(postgresql_restore.PostgreSQLRestoreVerificationStore, "resolve",
                             side_effect=OperationError("ops.protection.reference_missing")), \
                patch.object(postgresql_restore, "list_recovery_point_previews") as preview:
            with self.assertRaises(OperationError):
                postgresql_restore.perform(self.args, lambda key: key,
                                           workflow_factory=lambda **kwargs: self.workflow)
        preview.assert_not_called()
        self.assertEqual(self.workflow.calls, [])

    def test_request_file_rejects_duplicate_keys_and_symlink(self):
        self.request_file.write_text('{"schemaVersion":"x","schemaVersion":"y"}',
                                     encoding="utf-8")
        with self.assertRaises(OperationError):
            postgresql_restore._read_request(str(self.request_file))
        link = Path(self.temp.name) / "request-link.json"
        link.symlink_to(self.request_file)
        with self.assertRaises(OperationError):
            postgresql_restore._read_request(str(link))


if __name__ == "__main__":
    unittest.main()
