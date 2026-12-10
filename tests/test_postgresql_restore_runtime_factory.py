# SPDX-License-Identifier: MIT
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.protection.postgresql_restore_runtime import RegisteredPostgreSQLRestoreExecution
from scripts.operations.protection.postgresql_restore_workflow import PostgreSQLRestoreWorkflow
from scripts.operations.protection.restore_runtime_factory import create_local_postgresql_restore_workflow
from scripts.operations.protection.restore_runtime_factory import create_local_longhorn_restore_workflow
from scripts.operations.protection.longhorn_restore_workflow import LonghornPVCRestoreWorkflow
from scripts.operations.protection.longhorn_restore_execution import LonghornPVCRestoreExecution


class LocalPostgreSQLRestoreRuntimeFactoryTest(unittest.TestCase):
    def test_assembles_u2_d2_and_k1v_using_one_profile_directory(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as temporary:
            root = Path(temporary)
            verifier = object()
            with (patch("scripts.operations.protection.restore_runtime_factory.ProtectedReferenceStore") as refs,
                  patch("scripts.operations.protection.restore_runtime_factory.ProfiledS3PostgreSQLArtifactFetcher") as fetcher,
                  patch("scripts.operations.protection.restore_runtime_factory.PostgreSQLRestoreTargetStore") as targets,
                  patch("scripts.operations.protection.restore_runtime_factory.AgePrivateIdentityStore") as identities,
                  patch("scripts.operations.protection.restore_runtime_factory.SQLiteRestoreOutcomeStore") as outcomes,
                  patch("scripts.operations.protection.restore_runtime_factory.private_directory",
                        side_effect=lambda value: value)):
                workflow = create_local_postgresql_restore_workflow(
                    profile_directory=root / "profiles", artifact_directory=root / "artifacts",
                    history_directory=root / "history", s3_target_id="catalog",
                    verifier=verifier)
            self.assertIsInstance(workflow, PostgreSQLRestoreWorkflow)
            self.assertIsInstance(workflow.execution, RegisteredPostgreSQLRestoreExecution)
            fetcher.assert_called_once_with(refs.return_value, "catalog", root / "artifacts")
            self.assertEqual(targets.call_args.args, (root / "profiles",))
            self.assertEqual(identities.call_args.args, (root / "profiles",))
            self.assertIs(workflow.execution.verifier, verifier)
            outcomes.assert_called_once_with(root / "history")

    def test_assembles_longhorn_u2_l2_and_k1v_with_required_content_verifier(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as temporary:
            root = Path(temporary)
            verifier = object()
            with (patch("scripts.operations.protection.restore_runtime_factory.ProtectedReferenceStore") as refs,
                  patch("scripts.operations.protection.restore_runtime_factory.Kubernetes") as api,
                  patch("scripts.operations.protection.restore_runtime_factory.SQLiteRestoreOutcomeStore") as outcomes):
                workflow = create_local_longhorn_restore_workflow(
                    profile_directory=root / "profiles", history_directory=root / "history",
                    kubeconfig="/protected/target.conf", verifier=verifier)
            self.assertIsInstance(workflow, LonghornPVCRestoreWorkflow)
            self.assertIsInstance(workflow.execution, LonghornPVCRestoreExecution)
            api.assert_called_once_with("/protected/target.conf", None, None, None)
            self.assertIs(workflow.points.references, refs.return_value)
            self.assertIs(workflow.execution.verifier, verifier)
            outcomes.assert_called_once_with(root / "history")


if __name__ == "__main__":
    unittest.main()
