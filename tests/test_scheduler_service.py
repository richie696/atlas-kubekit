# SPDX-License-Identifier: MIT
"""Scheduler host adapter connects CLI paths and graceful termination."""
import unittest
from unittest.mock import patch

from scripts.operations.protection import scheduler_service


class FakeWorker:
    def __init__(self):
        self.calls = []

    def run_forever(self, event, interval_seconds):
        self.calls.append((event, interval_seconds))
        event.set()


class SchedulerServiceTest(unittest.TestCase):
    def test_service_passes_all_shared_state_paths_and_interval_to_worker(self):
        worker = FakeWorker()
        with patch.object(scheduler_service.signal, "signal"):
            result = scheduler_service.main([
                "--policy-dir", "/state/policies",
                "--protection-history-dir", "/state/history",
                "--profile-dir", "/state/profiles",
                "--protection-artifact-dir", "/state/artifacts",
                "--schedule-dir", "/state/schedules",
                "--interval-seconds", "17",
            ], worker_factory=lambda **kwargs: self.assert_runtime(kwargs, worker))
        self.assertEqual(result, 0)
        self.assertEqual(worker.calls[0][1], 17)
        self.assertTrue(worker.calls[0][0].is_set())

    @staticmethod
    def assert_runtime(kwargs, worker):
        expected = {
            "policy_directory": "/state/policies",
            "history_directory": "/state/history",
            "profile_directory": "/state/profiles",
            "artifact_directory": "/state/artifacts",
            "schedule_directory": "/state/schedules",
        }
        for key, value in expected.items():
            if kwargs[key] != value:
                raise AssertionError((key, kwargs[key], value))
        return worker


if __name__ == "__main__":
    unittest.main()
