# SPDX-License-Identifier: MIT
import copy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection.s3_recovery_points import (
    discover_recovery_points,
    publish_file_recovery_point,
    retrieve_file_recovery_point,
    select_recovery_point,
    _storage_failure,
)
from scripts.operations.protection.s3_retention import (
    execute_policy_retention,
    preview_policy_retention,
)
from scripts.operations.protection.object_store import ObjectDeleter, ObjectStore, ObjectStoreError
from scripts.operations.protection.s3_store import (
    S3Config,
    S3RequestError,
    S3Store,
    _response_indicates_clock_skew,
)
from scripts.operations.protection.backup_execution import BackupExecution, S3RecoveryPointAdapter
from scripts.operations.protection.run_history import RunHistory


ROOT = Path(__file__).resolve().parents[1]


class MemoryStore:
    def __init__(self, target_id="offsite-a"):
        self.target_id = target_id
        self.objects = {}
        self.fail_marker_after_write = False
        self.fail_delete_key = None

    def put_file(self, key, path, if_absent=False):
        if if_absent and key in self.objects:
            raise S3RequestError(412, "precondition-failed")
        self.objects[key] = Path(path).read_bytes()

    def put_bytes(self, key, data, if_absent=False):
        if if_absent and key in self.objects:
            raise S3RequestError(412, "precondition-failed")
        self.objects[key] = data
        if self.fail_marker_after_write and key.startswith("requests/"):
            self.fail_marker_after_write = False
            raise S3RequestError(0, "unreachable")

    def head(self, key):
        if key not in self.objects:
            raise S3RequestError(404, "not-found")
        return type("Object", (), {"size": len(self.objects[key])})()

    def get_to_file(self, key, path, *, max_bytes=None):
        if key not in self.objects:
            raise S3RequestError(404, "not-found")
        payload = self.objects[key]
        if max_bytes is not None and len(payload) > max_bytes:
            raise S3RequestError(0, "response-too-large")
        Path(path).write_bytes(payload)
        Path(path).chmod(0o600)

    def get(self, key):
        if key not in self.objects:
            raise S3RequestError(404, "not-found")
        return self.objects[key]

    def delete(self, key):
        if self.fail_delete_key == key:
            self.fail_delete_key = None
            raise ObjectStoreError(0, "unreachable")
        self.objects.pop(key, None)

    def list(self, prefix, continuation_token=None):
        from scripts.operations.protection.s3_store import S3Object
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        return tuple(S3Object(key, len(self.objects[key]), "") for key in keys), None


class S3RecoveryPointTest(unittest.TestCase):
    def test_delete_is_an_optional_capability_not_a_base_store_requirement(self):
        self.assertNotIn("delete", ObjectStore.__dict__)
        self.assertIn("delete", ObjectDeleter.__dict__)

    def setUp(self):
        self.manifest, _, self.volume = json.loads(
            (ROOT / "examples/recovery-point-manifests.json").read_text())
        self.attempt, self.retry = json.loads((ROOT / "examples/backup-run-retry.json").read_text())
        self.artifact = b"verified encrypted test fixture"
        self.manifest["artifact"].update(
            size=len(self.artifact), sha256=hashlib.sha256(self.artifact).hexdigest())
        self.retry = dict(self.retry, status="running", endedAt=None,
                          errorCode=None, recoveryPointId=None)
        self.store = MemoryStore()
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.lock_directory = Path(self.temporary.name) / "coordination-locks"
        lock_directory = patch(
            "scripts.operations.protection.coordination._lock_directory",
            return_value=self.lock_directory,
        )
        lock_directory.start()
        self.addCleanup(lock_directory.stop)
        self.path = Path(self.temporary.name) / self.manifest["artifact"]["fileName"]
        self.path.write_bytes(self.artifact)

    def test_live_smoke_payload_contains_importable_runtime_dependencies(self):
        manifest = ROOT / "tests/e2e/s3_recovery_points_payload.list"
        paths = [line.strip() for line in manifest.read_text().splitlines() if line.strip()]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertIn("tests/e2e/s3_recovery_points_smoke.py", paths)
        self.assertTrue(all(not Path(path).is_absolute() and ".." not in Path(path).parts
                            for path in paths))

        with tempfile.TemporaryDirectory(prefix="atlas-s3-payload-") as directory:
            root = Path(directory)
            for relative in paths:
                source = ROOT / relative
                self.assertTrue(source.is_file(), relative)
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            environment = dict(os.environ)
            environment["PYTHONPATH"] = str(root)
            result = subprocess.run(
                [sys.executable, "-c",
                 "import runpy; runpy.run_path('tests/e2e/s3_recovery_points_smoke.py')"],
                cwd=root, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_native_longhorn_publication_writes_only_idempotent_completion_marker(self):
        from scripts.operations.protection.backup_execution import S3RecoveryPointAdapter

        point = copy.deepcopy(self.volume)
        attempt = dict(
            self.retry,
            requestId=point["requestId"], runId=point["runId"],
            objectKind=point["objectKind"], objectId=point["objectId"],
            namespace=point["namespace"], objectName=point["objectName"],
        )
        publisher = S3RecoveryPointAdapter(self.store)
        result, published = publisher.publish(point, attempt, artifact=None)
        marker = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
        self.assertEqual((result, published), ("published", point))
        self.assertEqual(set(self.store.objects), {marker})
        self.assertEqual(publisher.find(point["clusterIdentity"], point["requestId"]), point)
        self.assertEqual(publisher.publish(point, attempt, artifact=None), ("replay", point))

    def tearDown(self):
        self.temporary.cleanup()

    def _publish_retention_point(self, ordinal, *, policy_id="nightly", file_bytes=None):
        payload = file_bytes or (f"verified-point-{ordinal}".encode())
        point = copy.deepcopy(self.manifest)
        point.update(
            recoveryPointId=f"retention-point-{ordinal}",
            requestId=f"retention-request-{ordinal}",
            runId=f"retention-run-{ordinal}",
            policyId=policy_id,
            dataAt=f"2026-01-{ordinal:02d}T00:00:00Z",
            completedAt=f"2026-01-{ordinal:02d}T00:01:00Z",
        )
        point["artifact"].update(
            fileName=f"retention-{ordinal}.age", size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest())
        attempt = dict(
            self.attempt,
            policyId=policy_id,
            requestId=point["requestId"],
            runId=point["runId"],
            objectName=point["objectName"],
            status="running", endedAt=None, errorCode=None, recoveryPointId=None,
        )
        source = Path(self.temporary.name) / point["artifact"]["fileName"]
        source.write_bytes(payload)
        publish_file_recovery_point(self.store, point, attempt, source)
        return point

    def test_retention_preview_and_execution_keep_newest_verified_points(self):
        points = [self._publish_retention_point(i) for i in range(1, 4)]
        plan = preview_policy_retention(self.store, "cluster-lab-0001", "nightly", 2)
        self.assertEqual(plan["protectedRecoveryPointIds"], [
            points[1]["recoveryPointId"], points[2]["recoveryPointId"]
        ])
        self.assertEqual([row["manifest"]["recoveryPointId"] for row in plan["actions"]],
                         [points[0]["recoveryPointId"]])

        journal = Path(self.temporary.name) / "state" / "retention.json"
        result = execute_policy_retention(self.store, plan, journal)
        self.assertEqual(result["deletedRecoveryPointIds"], [points[0]["recoveryPointId"]])
        self.assertFalse(journal.exists())
        remaining = discover_recovery_points(self.store, "cluster-lab-0001")
        self.assertEqual({row["recoveryPointId"] for row in remaining},
                         {points[1]["recoveryPointId"], points[2]["recoveryPointId"]})
        selected = select_recovery_point(remaining, "postgresql", "inventory")
        destination = Path(self.temporary.name) / "retained.age"
        retrieve_file_recovery_point(self.store, selected, destination)
        self.assertEqual(destination.read_bytes(), b"verified-point-3")

    def test_retention_cannot_delete_marker_or_artifact_during_recovery_fetch(self):
        point = self._publish_retention_point(1)
        self._publish_retention_point(2)
        plan = preview_policy_retention(self.store, "cluster-lab-0001", "nightly", 1)
        download_started = threading.Event()
        release_download = threading.Event()

        class PausingDownloadStore(MemoryStore):
            def __init__(inner, delegate):
                inner.delegate = delegate
                inner.target_id = delegate.target_id

            def __getattr__(inner, name):
                return getattr(inner.delegate, name)

            def get_to_file(inner, key, path, *, max_bytes=None):
                download_started.set()
                if not release_download.wait(timeout=5):
                    raise TimeoutError("test did not release paused recovery download")
                return inner.delegate.get_to_file(key, path, max_bytes=max_bytes)

        destination = Path(self.temporary.name) / "concurrent-fetch.age"
        fetch_result = []
        fetch_errors = []

        def fetch():
            try:
                fetch_result.append(retrieve_file_recovery_point(
                    PausingDownloadStore(self.store), point, destination))
            except BaseException as error:
                fetch_errors.append(error)

        worker = threading.Thread(target=fetch)
        worker.start()
        self.assertTrue(download_started.wait(timeout=5))
        journal = Path(self.temporary.name) / "state" / "concurrent-retention.json"
        try:
            with self.assertRaises(OperationError) as caught:
                execute_policy_retention(self.store, plan, journal)
            self.assertEqual(caught.exception.key, "ops.error.locked")
            self.assertEqual(len(discover_recovery_points(self.store, "cluster-lab-0001")), 2)
        finally:
            release_download.set()
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(fetch_errors, [])
        self.assertEqual(fetch_result[0][0]["recoveryPointId"], point["recoveryPointId"])
        self.assertEqual(destination.read_bytes(), b"verified-point-1")
        result = execute_policy_retention(self.store, plan, journal)
        self.assertEqual(result["deletedRecoveryPointIds"], [point["recoveryPointId"]])

    def test_recovery_fetch_refuses_while_retention_holds_target_lock(self):
        point = self._publish_retention_point(1)
        self._publish_retention_point(2)
        plan = preview_policy_retention(self.store, "cluster-lab-0001", "nightly", 1)
        deletion_started = threading.Event()
        release_deletion = threading.Event()

        class PausingDeleteStore(MemoryStore):
            def __init__(inner, delegate):
                inner.delegate = delegate
                inner.target_id = delegate.target_id

            def __getattr__(inner, name):
                return getattr(inner.delegate, name)

            def delete(inner, key):
                if key.startswith("requests/"):
                    deletion_started.set()
                    if not release_deletion.wait(timeout=5):
                        raise TimeoutError("test did not release paused retention deletion")
                return inner.delegate.delete(key)

        journal = Path(self.temporary.name) / "state" / "paused-retention.json"
        cleanup_result, cleanup_errors = [], []

        def cleanup():
            try:
                cleanup_result.append(execute_policy_retention(
                    PausingDeleteStore(self.store), plan, journal))
            except BaseException as error:
                cleanup_errors.append(error)

        worker = threading.Thread(target=cleanup)
        worker.start()
        self.assertTrue(deletion_started.wait(timeout=5))
        destination = Path(self.temporary.name) / "blocked-fetch.age"
        try:
            with self.assertRaises(OperationError) as caught:
                retrieve_file_recovery_point(self.store, point, destination)
            self.assertEqual(caught.exception.key, "ops.error.locked")
            self.assertFalse(destination.exists())
        finally:
            release_deletion.set()
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(cleanup_errors, [])
        self.assertEqual(len(cleanup_result), 1)
        self.assertFalse(destination.exists())

    def test_retention_does_not_prune_until_enough_verified_points_remain(self):
        point = self._publish_retention_point(1)
        second = self._publish_retention_point(2)
        artifact_key = "cluster-lab-0001/nightly/retention-point-2/retention-run-2/retention-2.age"
        self.store.objects[artifact_key] = b"tampered"
        plan = preview_policy_retention(self.store, "cluster-lab-0001", "nightly", 2)
        self.assertEqual(plan["actions"], [])
        self.assertTrue(plan["insufficientVerifiedPoints"])
        self.assertEqual(plan["protectedRecoveryPointIds"], [point["recoveryPointId"]])
        result = execute_policy_retention(
            self.store, plan, Path(self.temporary.name) / "state" / "no-prune.json")
        self.assertTrue(result["insufficientVerifiedPoints"])
        self.assertIn(artifact_key, self.store.objects)

    def test_retention_journal_resumes_after_marker_delete_and_artifact_failure(self):
        point = self._publish_retention_point(1)
        self._publish_retention_point(2)
        self._publish_retention_point(3)
        plan = preview_policy_retention(self.store, "cluster-lab-0001", "nightly", 2)
        action = plan["actions"][0]
        self.store.fail_delete_key = action["artifactKey"]
        journal = Path(self.temporary.name) / "state" / "retention.json"
        with self.assertRaises(OperationError):
            execute_policy_retention(self.store, plan, journal)
        self.assertTrue(journal.exists())
        self.assertNotIn(action["markerKey"], self.store.objects)
        self.assertIn(action["artifactKey"], self.store.objects)

        result = execute_policy_retention(self.store, plan, journal)
        self.assertFalse(journal.exists())
        self.assertNotIn(action["artifactKey"], self.store.objects)
        self.assertEqual(result["retainedRecoveryPointIds"], plan["protectedRecoveryPointIds"])
        self.assertEqual(len(discover_recovery_points(self.store, "cluster-lab-0001")), 2)
        repeated = execute_policy_retention(self.store, plan, journal)
        self.assertTrue(repeated["alreadyCompleted"])

    def test_retention_rejects_a_forged_plan_before_any_delete(self):
        self._publish_retention_point(1)
        self._publish_retention_point(2)
        plan = preview_policy_retention(self.store, "cluster-lab-0001", "nightly", 1)
        plan["protectedRecoveryPointIds"] = []
        journal = Path(self.temporary.name) / "state" / "forged.json"
        with self.assertRaises(OperationError):
            execute_policy_retention(self.store, plan, journal)
        self.assertTrue(self.store.objects)
        self.assertFalse(journal.exists())

    def test_retention_preserves_an_artifact_referenced_by_another_marker(self):
        old = self._publish_retention_point(1)
        self._publish_retention_point(2)
        plan = preview_policy_retention(self.store, "cluster-lab-0001", "nightly", 1)
        action = next(item for item in plan["actions"]
                      if item["manifest"]["recoveryPointId"] == old["recoveryPointId"])
        shared = copy.deepcopy(old)
        shared.update(requestId="other-request")
        shared_marker = "requests/cluster-lab-0001/other-request.json"
        self.assertTrue(action["deleteArtifact"])

        class ReferenceAppearsDuringCleanup(MemoryStore):
            def __init__(inner, delegate):
                inner.delegate = delegate
                inner.target_id = delegate.target_id

            def __getattr__(inner, name):
                return getattr(inner.delegate, name)

            def delete(inner, key):
                inner.delegate.delete(key)
                if key == action["markerKey"]:
                    inner.delegate.put_bytes(shared_marker, json.dumps(shared).encode(),
                                              if_absent=True)

        journal = Path(self.temporary.name) / "state" / "retention.json"
        result = execute_policy_retention(ReferenceAppearsDuringCleanup(self.store), plan, journal)
        self.assertIn(action["artifactKey"], self.store.objects)
        self.assertIn(shared_marker, self.store.objects)
        self.assertEqual(result["sharedArtifactsPreserved"], [action["artifactKey"]])

    def test_discovery_rejects_repeated_pagination_token(self):
        class RepeatingPageStore(MemoryStore):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def list(self, prefix, continuation_token=None):
                self.calls += 1
                return (), "repeat"

        store = RepeatingPageStore()
        with self.assertRaises(OperationError):
            discover_recovery_points(store, "cluster-lab-0001")
        self.assertEqual(store.calls, 2)

    def test_publish_verifies_artifact_before_creating_discoverable_marker(self):
        state, point = publish_file_recovery_point(self.store, self.manifest,
                                                   self.attempt, self.path)
        self.assertEqual(state, "published")
        self.assertEqual(point, self.manifest)
        self.assertEqual(set(self.store.objects), {
            "cluster-lab-0001/nightly/point-01/run-01/inventory.dump.age",
            "requests/cluster-lab-0001/scheduled-0001.json",
        })
        self.assertEqual(discover_recovery_points(self.store, "cluster-lab-0001"),
                         (self.manifest,))
        selected = select_recovery_point(discover_recovery_points(
            self.store, "cluster-lab-0001"), "postgresql", "inventory")
        self.assertEqual(selected["recoveryPointId"], "point-01")
        destination = Path(self.temporary.name) / "download.age"
        _, downloaded = retrieve_file_recovery_point(self.store, selected, destination)
        self.assertEqual(downloaded.read_bytes(), self.artifact)
        self.assertEqual(downloaded.stat().st_mode & 0o777, 0o600)

    def test_retrieval_rejects_corruption_missing_object_and_overwrite(self):
        _, point = publish_file_recovery_point(self.store, self.manifest,
                                               self.attempt, self.path)
        destination = Path(self.temporary.name) / "already-exists.age"
        destination.write_bytes(b"keep-existing")
        with self.assertRaises(OperationError) as caught:
            retrieve_file_recovery_point(self.store, point, destination)
        self.assertEqual(caught.exception.key, "ops.protection.private_file")
        self.assertEqual(destination.read_bytes(), b"keep-existing")

        key = "cluster-lab-0001/nightly/point-01/run-01/inventory.dump.age"
        self.store.objects[key] = b"corrupted"
        with self.assertRaises(OperationError) as caught:
            retrieve_file_recovery_point(self.store, point, Path(self.temporary.name) / "bad.age")
        self.assertEqual(caught.exception.key, "ops.protection.integrity")

        del self.store.objects[key]
        with self.assertRaises(OperationError) as caught:
            retrieve_file_recovery_point(self.store, point, Path(self.temporary.name) / "missing.age")
        self.assertEqual(caught.exception.key, "ops.protection.s3_artifact_missing")

    def test_lost_receipt_retry_reuses_original_marker(self):
        self.store.fail_marker_after_write = True
        with self.assertRaises(OperationError) as caught:
            publish_file_recovery_point(self.store, self.manifest, self.attempt, self.path)
        self.assertEqual(caught.exception.key, "ops.protection.publication_unknown")
        state, point = publish_file_recovery_point(self.store, self.manifest,
                                                   self.retry, self.path)
        self.assertEqual((state, point["runId"]), ("replay", "run-01"))
        self.assertEqual(len(discover_recovery_points(self.store, "cluster-lab-0001")), 1)

    def test_p2_coordinates_lost_receipt_through_the_real_k1p_adapter(self):
        class Engine:
            calls = 0

            def execute(inner, request, run_id):
                inner.calls += 1
                point = copy.deepcopy(self.manifest)
                point["runId"] = run_id
                point["recoveryPointId"] = "point-p2-01"
                return point, self.path

        request = {key: self.manifest[key] for key in (
            "clusterIdentity", "policyId", "requestId", "objectKind", "objectId",
            "namespace", "objectName", "targetId", "parametersSha256", "engineVersion",
            "formatVersion"
        )}
        engine = Engine()
        coordinator = BackupExecution(RunHistory(Path(self.temporary.name) / "p2-state"),
            engine, S3RecoveryPointAdapter(self.store))
        self.store.fail_marker_after_write = True

        first = coordinator.execute(request)
        retry = coordinator.execute(request)
        history = coordinator.history.attempts(request["clusterIdentity"], request["requestId"])

        self.assertEqual(first["state"], "publication-unknown")
        self.assertEqual(retry["state"], "published")
        self.assertEqual([row["status"] for row in history],
                         ["publication-unknown", "published"])
        self.assertEqual(history[0]["runId"] != history[1]["runId"], True)
        self.assertEqual(history[1]["recoveryPointId"], "point-p2-01")
        self.assertEqual(engine.calls, 1)
        self.assertEqual(len(discover_recovery_points(self.store, "cluster-lab-0001")), 1)

    def test_s3_live_smoke_p2_scenarios_are_regressed_with_memory_store(self):
        from tests.e2e.s3_recovery_points_smoke import run_p2_live_scenarios

        config = SimpleNamespace(
            target_id=self.store.target_id,
            access_key="e2e-test-access",
            secret_key="e2e-test-secret",
        )
        run_p2_live_scenarios(self.store, config, self.temporary.name, self.artifact)
        points = discover_recovery_points(self.store, "cluster-lab-0001")
        self.assertEqual(len(points), 2)
        self.assertEqual(
            {point["objectName"] for point in points},
            {"e0-p2-concurrent-db", "e0-p2-retry-db"},
        )

    def test_conflicting_source_or_parameters_do_not_replace_existing_marker(self):
        publish_file_recovery_point(self.store, self.manifest, self.attempt, self.path)
        conflict = copy.deepcopy(self.manifest)
        conflict["objectId"] = "other-database"
        changed_attempt = dict(self.retry, objectId="other-database")
        with self.assertRaises(OperationError) as caught:
            publish_file_recovery_point(self.store, conflict, changed_attempt, self.path)
        self.assertEqual(caught.exception.key, "ops.protection.request_conflict")
        self.assertEqual(len(discover_recovery_points(self.store, "cluster-lab-0001")), 1)

    def test_rejects_pvc_native_reference_and_artifact_hash_mismatch(self):
        with self.assertRaises(OperationError):
            publish_file_recovery_point(self.store, self.volume, self.attempt, self.path)
        self.path.write_bytes(b"changed")
        with self.assertRaises(OperationError) as caught:
            publish_file_recovery_point(self.store, self.manifest, self.attempt, self.path)
        self.assertEqual(caught.exception.key, "ops.protection.integrity")
        self.assertEqual(self.store.objects, {})

    def test_failed_new_upload_leaves_prior_completed_point_discoverable(self):
        publish_file_recovery_point(self.store, self.manifest, self.attempt, self.path)
        next_point = copy.deepcopy(self.manifest)
        next_point.update(recoveryPointId="point-next", requestId="scheduled-next", runId="run-next")
        next_attempt = dict(self.attempt, requestId="scheduled-next", runId="run-next",
                            status="running", endedAt=None, errorCode=None, recoveryPointId=None)

        class FailingUploadStore(MemoryStore):
            def __init__(self, delegate):
                self.delegate = delegate
                self.target_id = delegate.target_id

            def __getattr__(self, name):
                return getattr(self.delegate, name)

            def put_file(self, key, _path, if_absent=False):
                self.delegate.put_bytes(key, b"partial-upload", if_absent=if_absent)
                raise ObjectStoreError(0, "unreachable")

        with self.assertRaises(OperationError):
            publish_file_recovery_point(FailingUploadStore(self.store), next_point,
                                        next_attempt, self.path)
        found = discover_recovery_points(self.store, "cluster-lab-0001")
        self.assertEqual([row["recoveryPointId"] for row in found], ["point-01"])
        interrupted_key = (
            "cluster-lab-0001/nightly/point-next/run-next/inventory.dump.age"
        )
        self.assertEqual(self.store.objects[interrupted_key], b"partial-upload")
        selected = select_recovery_point(found, "postgresql", "inventory")
        recovered = Path(self.temporary.name) / "prior-point-after-interruption.age"
        retrieve_file_recovery_point(self.store, selected, recovered)
        self.assertEqual(recovered.read_bytes(), self.artifact)

    def test_config_requires_private_explicit_credentials_and_target_alias(self):
        with self.assertRaises(OperationError):
            S3Config.from_env({})
        config = S3Config.from_env({
            "ATLAS_S3_ENDPOINT": "https://s3.example.test",
            "ATLAS_S3_BUCKET": "atlas",
            "ATLAS_S3_ACCESS_KEY": "test-access",
            "ATLAS_S3_SECRET_KEY": "never-render-this",
            "ATLAS_S3_TARGET_ID": "offsite-a",
        })
        self.assertEqual(config.target_id, "offsite-a")
        self.assertNotIn("never-render-this", repr(config))

    def test_cleartext_s3_credentials_require_explicit_private_lab_endpoint(self):
        values = {
            "ATLAS_S3_ENDPOINT": "http://10.20.1.21:9000",
            "ATLAS_S3_BUCKET": "atlas",
            "ATLAS_S3_ACCESS_KEY": "test-access",
            "ATLAS_S3_SECRET_KEY": "test-secret",
            "ATLAS_S3_TARGET_ID": "offsite-a",
        }
        with self.assertRaises(OperationError) as caught:
            S3Config.from_env(values)
        self.assertEqual(caught.exception.key, "ops.protection.s3_tls_required")
        with self.assertRaises(OperationError) as caught:
            S3Config.from_env(dict(values, ATLAS_S3_INSECURE_LAB_HTTP="1",
                                   ATLAS_S3_ENDPOINT="http://s3.example.test"))
        self.assertEqual(caught.exception.key, "ops.protection.s3_tls_required")
        config = S3Config.from_env(dict(values, ATLAS_S3_INSECURE_LAB_HTTP="1"))
        self.assertEqual(config.endpoint, "http://10.20.1.21:9000")


class S3ClockSkewClassificationTest(unittest.TestCase):
    def test_only_valid_dates_beyond_threshold_are_clock_skew(self):
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

        def response_date(offset_seconds):
            return {"date": format_datetime(now + timedelta(seconds=offset_seconds), usegmt=True)}

        self.assertFalse(_response_indicates_clock_skew(response_date(900), now=now))
        self.assertTrue(_response_indicates_clock_skew(response_date(901), now=now))
        self.assertTrue(_response_indicates_clock_skew(response_date(-901), now=now))

    def test_missing_invalid_or_timezone_naive_dates_are_not_clock_skew(self):
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        self.assertFalse(_response_indicates_clock_skew({}, now=now))
        self.assertFalse(_response_indicates_clock_skew({"date": "not-a-date"}, now=now))
        self.assertFalse(_response_indicates_clock_skew(
            {"date": "Thu, 04 Dec 2026 12:00:00"}, now=now
        ))

    def test_naive_local_clock_is_not_used_for_classification(self):
        self.assertFalse(_response_indicates_clock_skew(
            {"date": "Thu, 04 Dec 2026 12:00:00 GMT"},
            now=datetime(2026, 12, 4, 12, 0),
        ))


class S3AdapterTest(unittest.TestCase):
    def test_sigv4_path_style_put_get_head_and_paginated_list(self):
        objects = {}
        request_log = []
        current_http_date = format_datetime(datetime.now(timezone.utc), usegmt=True)
        stale_http_date = format_datetime(
            datetime.now(timezone.utc) - timedelta(hours=2), usegmt=True
        )

        class Handler(BaseHTTPRequestHandler):
            def date_time_string(self, timestamp=None):
                override = getattr(self, "_test_date_override", None)
                return override if override is not None else super().date_time_string(timestamp)

            def do_PUT(self):
                request_log.append((self.command, self.headers.get("Authorization", ""),
                                    self.headers.get("x-amz-content-sha256", "")))
                key = unquote(urlsplit(self.path).path.split("/", 2)[2])
                if self.headers.get("If-None-Match") == "*" and key in objects:
                    self.send_response(412); self.end_headers(); return
                objects[key] = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200); self.end_headers()

            def do_HEAD(self):
                key = unquote(urlsplit(self.path).path.split("/", 2)[2])
                if key not in objects:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200); self.send_header("Content-Length", str(len(objects[key])))
                self.send_header("ETag", '"fixture"'); self.end_headers()

            def do_DELETE(self):
                key = unquote(urlsplit(self.path).path.split("/", 2)[2])
                if key not in objects:
                    self.send_response(404); self.end_headers(); return
                objects.pop(key)
                self.send_response(204); self.end_headers()

            def do_GET(self):
                request_log.append((self.command, self.headers.get("Authorization", ""),
                                    self.headers.get("x-amz-content-sha256", "")))
                parsed = urlsplit(self.path)
                if parsed.path.endswith("/clock-skew"):
                    self._test_date_override = stale_http_date
                    self.send_response(403); self.end_headers(); return
                elif parsed.path.endswith("/bad-credentials"):
                    self._test_date_override = current_http_date
                    self.send_response(403); self.end_headers(); return
                elif parsed.path.endswith("/oversized"):
                    payload = b"x" * 64
                elif parsed.path.endswith("/interrupted"):
                    self.send_response(200)
                    self.send_header("Content-Length", "64")
                    self.end_headers()
                    self.wfile.write(b"partial")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                elif parsed.path.endswith("/chunked-oversized"):
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for chunk in (b"x" * 8, b"y" * 8, b"z" * 8):
                        self.wfile.write((format(len(chunk), "x") + "\r\n").encode())
                        self.wfile.write(chunk + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                    return
                elif "prefix=doctype" in parsed.query:
                    payload = (b'<!DOCTYPE x [<!ENTITY e "boom">]><ListBucketResult>'
                               b'<IsTruncated>false</IsTruncated></ListBucketResult>')
                elif "prefix=utf16doctype" in parsed.query:
                    payload = ('<?xml version="1.0" encoding="UTF-16"?>'
                               '<!DOCTYPE x [<!ENTITY e "boom">]><ListBucketResult>'
                               '<IsTruncated>false</IsTruncated></ListBucketResult>').encode("utf-16")
                elif "prefix=badroot" in parsed.query:
                    payload = (b'<Unexpected xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                               b'<IsTruncated>false</IsTruncated></Unexpected>')
                elif "prefix=badflag" in parsed.query:
                    payload = (b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                               b'<IsTruncated>sometimes</IsTruncated></ListBucketResult>')
                elif "continuation-token=next" in parsed.query:
                    payload = (b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                               b'<Contents><Key>cluster/b.json</Key><Size>8</Size><ETag>"y"</ETag></Contents>'
                               b'<IsTruncated>false</IsTruncated></ListBucketResult>')
                elif "list-type=2" in parsed.query:
                    payload = (b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                               b'<Contents><Key>cluster/a.json</Key><Size>7</Size><ETag>"x"</ETag></Contents>'
                               b'<IsTruncated>true</IsTruncated><NextContinuationToken>next</NextContinuationToken>'
                               b'</ListBucketResult>')
                else:
                    key = unquote(parsed.path.split("/", 2)[2])
                    if key not in objects:
                        self.send_response(404); self.end_headers(); return
                    payload = objects[key]
                self.send_response(200); self.send_header("Content-Length", str(len(payload)))
                self.end_headers(); self.wfile.write(payload)

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = S3Config(f"http://127.0.0.1:{server.server_port}", "bucket", "access", "secret")
            store = S3Store(config)
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source"
                target = Path(directory) / "target"
                source.write_bytes(b"streamed payload")
                size, digest = store.put_file("cluster/backup.age", source, if_absent=True)
                self.assertEqual((size, digest), (16, hashlib.sha256(b"streamed payload").hexdigest()))
                self.assertEqual(store.head("cluster/backup.age").size, size)
                store.get_to_file("cluster/backup.age", target)
                self.assertEqual(target.read_bytes(), source.read_bytes())
                store.delete("cluster/backup.age")
                store.delete("cluster/backup.age")
                self.assertNotIn("cluster/backup.age", objects)
                with self.assertRaises(ObjectStoreError) as caught:
                    store.get_to_file("oversized", Path(directory) / "oversized", max_bytes=16)
                self.assertEqual(caught.exception.code, "response-too-large")
                self.assertFalse((Path(directory) / "oversized").exists())
                chunked = Path(directory) / "chunked-oversized"
                with self.assertRaises(ObjectStoreError) as caught:
                    store.get_to_file("chunked-oversized", chunked, max_bytes=16)
                self.assertEqual(caught.exception.code, "response-too-large")
                self.assertFalse(chunked.exists())
                interrupted = Path(directory) / "interrupted"
                with self.assertRaises(ObjectStoreError) as caught:
                    store.get_to_file("interrupted", interrupted, max_bytes=64)
                self.assertEqual(caught.exception.code, "unreachable")
                self.assertFalse(interrupted.exists())
                existing = Path(directory) / "existing"
                existing.write_bytes(b"keep")
                with self.assertRaises(OperationError):
                    store.get_to_file("missing", existing)
                self.assertEqual(existing.read_bytes(), b"keep")
                first, token = store.list("cluster/")
                self.assertEqual((first[0].key, token), ("cluster/a.json", "next"))
                second, token = store.list("cluster/", token)
                self.assertEqual((second[0].key, token), ("cluster/b.json", None))
                with self.assertRaises(ObjectStoreError) as caught:
                    store.list("doctype")
                self.assertEqual(caught.exception.code, "invalid-list-response")
                for prefix in ("utf16doctype", "badroot", "badflag"):
                    with self.assertRaises(ObjectStoreError) as caught:
                        store.list(prefix)
                    self.assertEqual(caught.exception.code, "invalid-list-response")
                with self.assertRaises(S3RequestError) as caught:
                    store.get("clock-skew")
                self.assertEqual(caught.exception.code, "clock-skew")
                with self.assertRaises(S3RequestError) as caught:
                    store.get("bad-credentials")
                self.assertEqual(caught.exception.code, "credential-rejected")
                self.assertEqual(
                    _storage_failure(S3RequestError(403, "clock-skew")).key,
                    "ops.protection.s3_clock_skew",
                )
            self.assertTrue(all(row[1].startswith("AWS4-HMAC-SHA256 Credential=access/")
                                for row in request_log))
            self.assertTrue(all(len(row[2]) == 64 for row in request_log))
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
