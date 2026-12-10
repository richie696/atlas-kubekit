# SPDX-License-Identifier: MIT
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from threading import Event
import unittest

from scripts.operations.protection.policy import read_policy
from scripts.operations.protection.scheduler import ScheduleStore
from scripts.operations.protection.scheduler_worker import BackupSchedulerWorker


ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)


def policy():
    return read_policy({
        "schemaVersion": "backup-policy/v1beta1",
        "policyId": "worker-test",
        "clusterIdentity": "cluster-worker-test-01",
        "objectKind": "postgresql",
        "objectId": "db-01",
        "namespace": None,
        "objectName": "inventory",
        "periodSeconds": 60,
        "retentionCount": 7,
        "targetId": "offsite-a",
        "credentialRef": "secret://s3/profile@v1",
        "enabled": True,
    })


class AdvancingStopEvent:
    def __init__(self, now, stop_after):
        self.now = now
        self.stop_after = stop_after
        self.wait_calls = 0
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, interval):
        self.wait_calls += 1
        self.now[0] += timedelta(seconds=interval)
        self.stopped = self.wait_calls >= self.stop_after
        return self.stopped


class RetryExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, saved_policy, request_id, scheduled_at):
        self.calls.append((saved_policy, request_id, scheduled_at))
        if len(self.calls) == 1:
            raise RuntimeError("sensitive-provider-detail")
        return {"state": "published"}


class BackupSchedulerWorkerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(self.temp.cleanup)
        self.store = ScheduleStore(Path(self.temp.name) / "scheduler")

    def test_worker_ticks_immediately_retries_durable_occurrence_and_stops(self):
        now = [START]
        executor = RetryExecutor()
        stop_event = AdvancingStopEvent(now, stop_after=3)
        worker = BackupSchedulerWorker(
            self.store, lambda: [policy()], executor, lambda: now[0]
        )

        worker.run_forever(stop_event, interval_seconds=60)

        self.assertEqual(stop_event.wait_calls, 3)
        self.assertEqual(len(executor.calls), 2)
        self.assertEqual(executor.calls[0][1], executor.calls[1][1])
        self.assertEqual(executor.calls[0][2], executor.calls[1][2])
        self.assertIsNone(self.store.rows()[0]["pendingRequestId"])
        self.assertNotIn("sensitive-provider-detail",
                         self.store.path.read_bytes().decode("latin1"))

    def test_worker_does_not_tick_after_shutdown_was_requested(self):
        class StoppedEvent:
            def is_set(self):
                return True

            def wait(self, _interval):
                self.fail("already-stopped worker must not wait")

        class CountingStore:
            def __init__(self):
                self.calls = 0

            def tick(self, *_args):
                self.calls += 1

        store = CountingStore()
        worker = BackupSchedulerWorker(store, lambda: (), object(), lambda: START)
        worker.run_forever(StoppedEvent())
        self.assertEqual(store.calls, 0)

    def test_shutdown_during_inflight_tick_waits_for_it_then_exits(self):
        class StopDuringTickStore:
            def __init__(self):
                self.calls = 0
                self.finished = False

            def tick(self, *_args):
                self.calls += 1
                # Model SIGTERM arriving while a synchronous backup is running.
                stop_event.set()
                self.finished = True

        stop_event = Event()
        store = StopDuringTickStore()
        worker = BackupSchedulerWorker(store, lambda: (), object(), lambda: START)

        worker.run_forever(stop_event)

        self.assertEqual(store.calls, 1)
        self.assertTrue(store.finished)

    def test_worker_propagates_store_failure_to_process_supervisor(self):
        class BrokenStore:
            def tick(self, *_args):
                raise RuntimeError("state store unavailable")

        class NeverWaitedEvent:
            def __init__(self):
                self.wait_calls = 0

            def is_set(self):
                return False

            def wait(self, _interval):
                self.wait_calls += 1
                return False

        stop_event = NeverWaitedEvent()
        worker = BackupSchedulerWorker(BrokenStore(), lambda: (), object(), lambda: START)
        with self.assertRaisesRegex(RuntimeError, "state store unavailable"):
            worker.run_forever(stop_event)
        self.assertEqual(stop_event.wait_calls, 0)

    def test_worker_rejects_invalid_interval_before_touching_store(self):
        class CountingStore:
            def __init__(self):
                self.calls = 0

            def tick(self, *_args):
                self.calls += 1

        class StopImmediately:
            def is_set(self):
                return True

            def wait(self, _interval):
                return True

        store = CountingStore()
        worker = BackupSchedulerWorker(store, lambda: (), object(), lambda: START)
        for interval in (0, -1, True, float("nan"), float("inf"), 10 ** 1000, "5"):
            with self.subTest(interval=interval):
                with self.assertRaises(ValueError):
                    worker.run_forever(StopImmediately(), interval_seconds=interval)
        self.assertEqual(store.calls, 0)


if __name__ == "__main__":
    unittest.main()
