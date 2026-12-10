# SPDX-License-Identifier: MIT
import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.operations.arguments import parser_for
from scripts.operations.commands import control_plane_restore
from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_workflow import confirmation_text


class ControlPlaneRestoreCommandTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.request_file = Path(self.temp.name) / "request.json"
        self.request = {
            "schemaVersion": "control-plane-restore-request/v1beta1",
            "clusterIdentity": "cluster-lab-0001", "recoveryPointId": "recovery-cp-01",
            "restoreRequestId": "restore-cp-01", "restoreTargetId": "cp-dr-isolated-01",
        }
        self.request_file.write_text(json.dumps(self.request), encoding="utf-8")
        self.request_file.chmod(0o600)
        self.args = SimpleNamespace(
            control_plane_restore_request_file=str(self.request_file),
            control_plane_restore_s3_target_id="s3-lab-01",
            control_plane_restore_confirmation=None,
            profile_dir=str(Path(self.temp.name) / "profiles"),
            protection_artifact_dir=str(Path(self.temp.name) / "artifacts"),
            protection_history_dir=str(Path(self.temp.name) / "history"),
        )
        self.preview = {
            "clusterIdentity": self.request["clusterIdentity"],
            "objectKind": "control-plane", "objectId": "cp1",
            "namespace": None, "objectName": "control-plane",
            "recoveryPointId": self.request["recoveryPointId"],
            "dataAt": "2026-12-04T01:00:00Z", "availability": "available",
        }
        self.source = SimpleNamespace(source_target_id="source-cp", cluster_identity="cluster-lab-0001",
                                      host="10.20.1.23", api_vip="10.20.1.30")
        self.target = SimpleNamespace(restore_target_id="cp-dr-isolated-01", host="10.20.1.27",
                                      api_vip="10.20.1.31", isolated=True)
        self.store = SimpleNamespace(create_for_target=lambda _target: object())
        self.outcome = {"schemaVersion": "restore-outcome/v1beta1",
                        "restoreRequestId": "restore-cp-01", "restoreRunId": "restore-run-01",
                        "recoveryPointId": "recovery-cp-01", "targetId": "cp-dr-isolated-01",
                        "status": "succeeded", "errorCode": None, "checks": []}

    def tearDown(self):
        self.temp.cleanup()

    def command_mocks(self, workflow_factory):
        return (
            patch.object(control_plane_restore, "ProtectedReferenceStore", return_value=self.store),
            patch.object(control_plane_restore, "ControlPlaneSourceTargetStore",
                         return_value=SimpleNamespace(resolve=lambda _identity: self.source)),
            patch.object(control_plane_restore, "ControlPlaneRestoreTargetStore",
                         return_value=SimpleNamespace(resolve=lambda _target: self.target)),
            patch.object(control_plane_restore, "list_recovery_point_previews",
                         return_value=[self.preview]),
        )

    def test_exact_confirmation_precedes_workflow_and_reports_result(self):
        calls = []
        self.args.control_plane_restore_confirmation = confirmation_text(self.request)

        class Workflow:
            def execute(self, request, confirmation):
                calls.append((request, confirmation))
                return self_outcome

        self_outcome = self.outcome
        patches = self.command_mocks(None)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = control_plane_restore.perform(
                    self.args, lambda key, *values: key,
                    workflow_factory=lambda **_kwargs: Workflow(),
                )
        self.assertEqual(result, 0)
        self.assertEqual(calls, [(self.request, confirmation_text(self.request))])
        self.assertIn('"requiredConfirmation": "' + confirmation_text(self.request) + '"',
                      output.getvalue())
        self.assertIn('"status": "succeeded"', output.getvalue())

    def test_wrong_confirmation_never_constructs_or_calls_restore_workflow(self):
        self.args.control_plane_restore_confirmation = "RESTORE wrong"
        called = []
        patches = self.command_mocks(None)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OperationError):
                control_plane_restore.perform(
                    self.args, lambda key, *values: key,
                    workflow_factory=lambda **_kwargs: called.append("factory"),
                )
        self.assertEqual(called, [])

    def test_cli_parser_exposes_confirmation_bound_restore(self):
        args = parser_for("en").parse_args([
            "--control-plane-restore", "--control-plane-restore-request-file", "request.json",
            "--control-plane-restore-s3-target-id", "s3-lab-01",
            "--control-plane-restore-confirmation", confirmation_text(self.request),
        ])
        self.assertEqual(args.action, "control-plane-restore")
        self.assertEqual(args.control_plane_restore_request_file, "request.json")


if __name__ == "__main__":
    unittest.main()
