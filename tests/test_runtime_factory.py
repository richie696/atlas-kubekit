# SPDX-License-Identifier: MIT
"""P4 composition factory tests verify one shared, private runtime graph."""
import stat
import tempfile
from pathlib import Path
import unittest
from datetime import datetime, timezone

from scripts.operations.protection.policy import PolicyStore
from scripts.operations.protection.reference_backup_provider import ReferenceBackupEngineProvider
from scripts.operations.protection.reference_store import ProtectedReferenceStore
from scripts.operations.protection.run_history import RunHistory
from scripts.operations.protection.runtime_composition import PolicyBackupRuntime
from scripts.operations.protection.runtime_factory import (
    create_local_runtime, create_local_scheduler_worker,
)
from scripts.operations.protection.scheduler import PolicyRuntimeScheduledBackupExecutor


class RuntimeFactoryTest(unittest.TestCase):
    def test_factory_builds_shared_runtime_and_private_state_directories(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            root = Path(root)
            paths = {
                "policy_directory": root / "policies",
                "history_directory": root / "history",
                "profile_directory": root / "profiles",
                "artifact_directory": root / "artifacts",
            }
            runtime = create_local_runtime(**paths)

            self.assertIsInstance(runtime, PolicyBackupRuntime)
            self.assertIsInstance(runtime.policies, PolicyStore)
            self.assertIsInstance(runtime.history, RunHistory)
            self.assertIsInstance(runtime.target_store_factory, ProtectedReferenceStore)
            self.assertIs(runtime.target_store_factory,
                          runtime.engine_provider.references)
            self.assertIsInstance(runtime.engine_provider, ReferenceBackupEngineProvider)
            self.assertEqual(runtime.engine_provider.artifact_directory, paths["artifact_directory"])
            for directory in (paths["policy_directory"], paths["history_directory"],
                              paths["profile_directory"], paths["artifact_directory"]):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_scheduler_factory_wraps_the_same_runtime_with_a_pinned_snapshot_executor(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            root = Path(root)
            paths = {
                "policy_directory": root / "policies",
                "history_directory": root / "history",
                "profile_directory": root / "profiles",
                "artifact_directory": root / "artifacts",
                "schedule_directory": root / "schedules",
            }
            worker = create_local_scheduler_worker(
                **paths, clock=lambda: datetime(2026, 12, 4, tzinfo=timezone.utc),
            )
            self.assertEqual(worker.run_once(), ())
            self.assertIsInstance(worker._executor, PolicyRuntimeScheduledBackupExecutor)
            runtime = worker._executor.runtime
            self.assertIs(runtime.target_store_factory, runtime.engine_provider.references)
            self.assertEqual(runtime.policies.list(), ())
            self.assertTrue(paths["schedule_directory"].joinpath("backup-schedules.sqlite").is_file())


if __name__ == "__main__":
    unittest.main()
