#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Live S3 conditional-publication smoke test; credentials arrive only via environment."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
from unittest.mock import patch
import contextlib
import io
from types import SimpleNamespace

from scripts.operations.models import OperationError
from scripts.operations.protection.backup_execution import BackupExecution, RunHistory
from scripts.operations.protection.s3_recovery_points import (
    discover_recovery_points,
    publish_file_recovery_point,
    retrieve_file_recovery_point,
    select_recovery_point,
)
from scripts.operations.protection.s3_retention import (
    execute_policy_retention,
    preview_policy_retention,
)
from scripts.operations.protection.backup_execution import S3RecoveryPointAdapter
from scripts.operations.protection.s3_store import (
    S3Config,
    S3RequestError,
    S3Store,
)
from scripts.operations.protection.policy import PolicyStore
from scripts.operations.commands import protection_retention


class DropOneMarkerReceipt:
    def __init__(self, delegate):
        self.delegate = delegate
        self.target_id = delegate.target_id
        self.dropped = False

    def __getattr__(self, name):
        return getattr(self.delegate, name)

    def put_bytes(self, key, data, if_absent=False):
        result = self.delegate.put_bytes(key, data, if_absent)
        if key.startswith("requests/") and not self.dropped:
            self.dropped = True
            raise S3RequestError(0, "unreachable")
        return result


class InterruptArtifactUpload:
    """Write a partial object, then simulate a failed upload before marker publication."""

    def __init__(self, delegate):
        self.delegate = delegate
        self.target_id = delegate.target_id

    def __getattr__(self, name):
        return getattr(self.delegate, name)

    def put_file(self, key, _path, if_absent=False):
        self.delegate.put_bytes(key, b"partial-upload", if_absent=if_absent)
        raise S3RequestError(0, "unreachable")


class LostP2PublishReceipt:
    def __init__(self, delegate):
        self.delegate = delegate
        self.dropped = False

    def find(self, cluster_identity, request_id):
        return self.delegate.find(cluster_identity, request_id)

    def publish(self, manifest, attempt, artifact):
        result = self.delegate.publish(manifest, attempt, artifact)
        if not self.dropped:
            self.dropped = True
            raise OperationError("ops.protection.publication_unknown")
        return result


class P2FixtureEngine:
    def __init__(self, artifact_path, artifact_bytes, config):
        self.artifact_path = artifact_path
        self.artifact_bytes = artifact_bytes
        self.config = config
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def execute(self, request, run_id):
        self.calls += 1
        self.started.set()
        self.release.wait(timeout=10)
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        manifest = {
            "schemaVersion": "recovery-point/v1beta1",
            "recoveryPointId": "e0-p2-point-" + run_id.removeprefix("run-"),
            "clusterIdentity": request["clusterIdentity"],
            "objectKind": request["objectKind"],
            "namespace": request["namespace"],
            "objectName": request["objectName"],
            "objectId": request["objectId"],
            "policyId": request["policyId"],
            "requestId": request["requestId"],
            "runId": run_id,
            "targetId": request["targetId"],
            "parametersSha256": request["parametersSha256"],
            "engineVersion": request["engineVersion"],
            "formatVersion": request["formatVersion"],
            "dataAt": now,
            "completedAt": now,
            "artifact": {
                "fileName": self.artifact_path.name,
                "size": len(self.artifact_bytes),
                "sha256": hashlib.sha256(self.artifact_bytes).hexdigest(),
                "encryption": "age",
                "recoveryKeyRef": "e0-key-v1",
            },
        }
        return manifest, self.artifact_path


def p2_request(config, object_name, suffix):
    return {
        "clusterIdentity": "cluster-lab-0001",
        "policyId": "e0-p2-policy",
        "requestId": "e0-p2-request-" + suffix,
        "objectKind": "postgresql",
        "objectId": "e0-p2-db-" + suffix,
        "namespace": None,
        "objectName": object_name,
        "targetId": config.target_id,
        "parametersSha256": hashlib.sha256(b"e0-p2-params").hexdigest(),
        "engineVersion": "postgresql-16",
        "formatVersion": "age-fixture-1",
    }


def run_p2_live_scenarios(store, config, directory, payload):
    artifact = Path(directory) / "p2-sample.dump.age"
    artifact.write_bytes(payload)
    publisher = S3RecoveryPointAdapter(store)
    history = RunHistory(Path(directory) / "p2-history")

    concurrent_request = p2_request(config, "e0-p2-concurrent-db", secrets.token_hex(6))
    concurrent_engine = P2FixtureEngine(artifact, payload, config)
    concurrent_engine.release.clear()
    coordinator = BackupExecution(history, concurrent_engine, publisher)
    first_result = []
    first_thread = threading.Thread(
        target=lambda: first_result.append(coordinator.execute(concurrent_request))
    )
    first_thread.start()
    if not concurrent_engine.started.wait(timeout=10):
        raise RuntimeError("P2 engine did not start for the concurrent request")
    try:
        coordinator.execute(concurrent_request)
    except OperationError as exc:
        if exc.key != "ops.error.locked":
            raise
    else:
        raise RuntimeError("concurrent P2 duplicate was not rejected by its request lock")
    finally:
        concurrent_engine.release.set()
        first_thread.join(timeout=10)
    concurrent_attempts = history.attempts(
        concurrent_request["clusterIdentity"], concurrent_request["requestId"]
    )
    if (
        first_thread.is_alive()
        or len(first_result) != 1
        or first_result[0]["state"] != "published"
        or concurrent_engine.calls != 1
        or [row["status"] for row in concurrent_attempts] != ["published"]
    ):
        raise RuntimeError("P2 concurrency did not produce exactly one published attempt")
    concurrent_points = [point for point in discover_recovery_points(
        store, concurrent_request["clusterIdentity"]
    ) if point["requestId"] == concurrent_request["requestId"]]
    if (
        len(concurrent_points) != 1
        or concurrent_points[0]["recoveryPointId"] != concurrent_attempts[0]["recoveryPointId"]
    ):
        raise RuntimeError("P2 concurrent request did not create exactly one matching remote point")

    retry_request = p2_request(config, "e0-p2-retry-db", secrets.token_hex(6))
    retry_engine = P2FixtureEngine(artifact, payload, config)
    retry_publisher = LostP2PublishReceipt(publisher)
    retry_coordinator = BackupExecution(history, retry_engine, retry_publisher)
    first = retry_coordinator.execute(retry_request)
    second = retry_coordinator.execute(retry_request)
    retry_attempts = history.attempts(retry_request["clusterIdentity"], retry_request["requestId"])
    if (
        first["state"] != "publication-unknown"
        or second["state"] != "published"
        or not second["replayed"]
        or retry_engine.calls != 1
        or [row["status"] for row in retry_attempts] != ["publication-unknown", "published"]
        or not retry_attempts[-1]["recoveryPointId"]
        or history.path.stat().st_mode & 0o777 != 0o600
    ):
        raise RuntimeError("P2 lost-receipt recovery did not preserve history and one remote point")
    retry_points = [point for point in discover_recovery_points(
        store, retry_request["clusterIdentity"]
    ) if point["requestId"] == retry_request["requestId"]]
    if len(retry_points) != 1 or retry_points[0]["recoveryPointId"] != retry_attempts[-1]["recoveryPointId"]:
        raise RuntimeError("P2 retry did not resolve to exactly one remote completion marker")
    history_bytes = history.path.read_bytes()
    if any(secret.encode() in history_bytes for secret in (config.access_key, config.secret_key)):
        raise RuntimeError("P2 run history contains an S3 credential")


def run_retention_live_scenario(store, config, directory, payload):
    """Keep verified points and exercise fetch/cleanup coordination on live S3."""
    points = []
    for ordinal in range(1, 4):
        suffix = secrets.token_hex(6)
        point_at = f"2026-11-0{ordinal}T00:00:00Z"
        point = {
            "schemaVersion": "recovery-point/v1beta1",
            "recoveryPointId": f"e0-retention-point-{ordinal}-{suffix}",
            "clusterIdentity": "cluster-lab-0001",
            "objectKind": "postgresql",
            "namespace": None,
            "objectName": "e0-retention-db",
            "objectId": "e0-retention-object",
            "policyId": "e0-retention",
            "requestId": "e0-retention-request-" + suffix,
            "runId": "e0-retention-run-" + suffix,
            "targetId": config.target_id,
            "parametersSha256": hashlib.sha256(suffix.encode()).hexdigest(),
            "engineVersion": "smoke-1",
            "formatVersion": "age-fixture-1",
            "dataAt": point_at,
            "completedAt": point_at,
            "artifact": {
                "fileName": "e0-retention-" + suffix + ".age",
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "encryption": "age",
                "recoveryKeyRef": "e0-key-v1",
            },
        }
        attempt = {
            "schemaVersion": "backup-run/v1beta1",
            "clusterIdentity": point["clusterIdentity"],
            "policyId": point["policyId"],
            "requestId": point["requestId"],
            "runId": point["runId"],
            "objectKind": point["objectKind"],
            "objectId": point["objectId"],
            "namespace": point["namespace"],
            "objectName": point["objectName"],
            "startedAt": point_at,
            "endedAt": None,
            "status": "running",
            "errorCode": None,
            "recoveryPointId": None,
        }
        artifact = Path(directory) / point["artifact"]["fileName"]
        artifact.write_bytes(payload)
        publish_file_recovery_point(store, point, attempt, artifact)
        points.append(point)

    plan = preview_policy_retention(store, "cluster-lab-0001", "e0-retention", 2)
    if (len(plan["protectedRecoveryPointIds"]) != 2
            or [action["manifest"]["recoveryPointId"] for action in plan["actions"]]
            != [points[0]["recoveryPointId"]]):
        raise RuntimeError("retention preview did not preserve the two newest verified points")
    journal = Path(directory) / "retention-state" / "cleanup.json"

    download_started = threading.Event()
    release_download = threading.Event()
    fetch_result, fetch_errors = [], []

    class PausingDownloadStore:
        target_id = store.target_id

        def get_to_file(self, key, path, *, max_bytes=None):
            download_started.set()
            if not release_download.wait(timeout=10):
                raise TimeoutError("test did not release the paused recovery download")
            return store.get_to_file(key, path, max_bytes=max_bytes)

        def __getattr__(self, name):
            return getattr(store, name)

    first_download = Path(directory) / "during-retention.age"

    def fetch_during_retention():
        try:
            fetch_result.append(retrieve_file_recovery_point(
                PausingDownloadStore(), points[0], first_download))
        except BaseException as error:
            fetch_errors.append(error)

    fetch_thread = threading.Thread(target=fetch_during_retention)
    fetch_thread.start()
    if not download_started.wait(timeout=10):
        release_download.set()
        fetch_thread.join(timeout=10)
        raise RuntimeError("recovery download did not reach the synchronization point")
    try:
        try:
            execute_policy_retention(store, plan, journal)
        except OperationError as error:
            if error.key != "ops.error.locked":
                raise
        else:
            raise RuntimeError("retention did not refuse while a recovery fetch held a read lock")
        if len(discover_recovery_points(store, "cluster-lab-0001")) < 3:
            raise RuntimeError("retention changed markers during a recovery fetch")
    finally:
        release_download.set()
        fetch_thread.join(timeout=10)
    if fetch_thread.is_alive() or fetch_errors:
        raise RuntimeError("the recovery fetch did not complete cleanly") from (
            fetch_errors[0] if fetch_errors else None
        )
    if first_download.read_bytes() != payload:
        raise RuntimeError("concurrent recovery fetch returned unexpected content")

    deletion_started = threading.Event()
    release_deletion = threading.Event()
    cleanup_result, cleanup_errors = [], []

    class PausingDeleteStore:
        target_id = store.target_id

        def delete(self, key):
            if key.startswith("requests/"):
                deletion_started.set()
                if not release_deletion.wait(timeout=10):
                    raise TimeoutError("test did not release the paused retention delete")
            return store.delete(key)

        def __getattr__(self, name):
            return getattr(store, name)

    def cleanup_during_fetch():
        try:
            cleanup_result.append(execute_policy_retention(
                PausingDeleteStore(), plan, journal))
        except BaseException as error:
            cleanup_errors.append(error)

    cleanup_thread = threading.Thread(target=cleanup_during_fetch)
    cleanup_thread.start()
    if not deletion_started.wait(timeout=10):
        release_deletion.set()
        cleanup_thread.join(timeout=10)
        raise RuntimeError("retention did not reach the synchronization point")
    blocked_download = Path(directory) / "during-cleanup.age"
    try:
        try:
            retrieve_file_recovery_point(store, points[0], blocked_download)
        except OperationError as error:
            if error.key != "ops.error.locked":
                raise
        else:
            raise RuntimeError("recovery fetch did not refuse while retention held a write lock")
        if blocked_download.exists():
            raise RuntimeError("a refused recovery fetch left a destination file")
    finally:
        release_deletion.set()
        cleanup_thread.join(timeout=10)
    if cleanup_thread.is_alive() or cleanup_errors or len(cleanup_result) != 1:
        raise RuntimeError("retention did not complete cleanly") from (
            cleanup_errors[0] if cleanup_errors else None
        )
    result = cleanup_result[0]
    if result["deletedRecoveryPointIds"] != [points[0]["recoveryPointId"]]:
        raise RuntimeError("retention execution deleted an unexpected point")
    # Repeating the same plan exercises already-absent marker/artifact DELETE behavior.
    repeated = execute_policy_retention(store, plan, journal)
    if not repeated["alreadyCompleted"]:
        raise RuntimeError("replaying a completed retention plan was not a safe no-op")
    remaining = [point for point in discover_recovery_points(store, "cluster-lab-0001")
                 if point["policyId"] == "e0-retention"]
    if {point["recoveryPointId"] for point in remaining} != {
        points[1]["recoveryPointId"], points[2]["recoveryPointId"]
    }:
        raise RuntimeError("retention did not preserve the expected points")
    latest = select_recovery_point(remaining, "postgresql", "e0-retention-db")
    downloaded = Path(directory) / "retained-after-cleanup.age"
    retrieve_file_recovery_point(store, latest, downloaded)
    if downloaded.read_bytes() != payload:
        raise RuntimeError("last retained point was not retrievable after cleanup")


def run_retention_cli_live_scenario(store, config, directory, payload):
    """Exercise the actual 06 CLI against disposable policy and live S3 objects."""
    cluster_id = "cluster-lab-0001"
    policy_id = "e0-cli-retention"
    now_points = []
    policy_dir = Path(directory) / "cli-policies"
    plan_dir = Path(directory) / "cli-retention-plans"
    policy = {
        "schemaVersion": "backup-policy/v1beta1", "policyId": policy_id,
        "clusterIdentity": cluster_id, "objectKind": "postgresql",
        "objectId": "e0-cli-object", "namespace": None, "objectName": "e0-cli-db",
        "periodSeconds": 3600, "retentionCount": 2, "targetId": config.target_id,
        "credentialRef": "secret://s3/e2e@v1", "enabled": True,
    }
    PolicyStore(policy_dir).save(policy)
    for ordinal in range(1, 4):
        suffix = secrets.token_hex(6)
        timestamp = f"2026-11-0{ordinal}T00:00:00Z"
        point = {
            "schemaVersion": "recovery-point/v1beta1",
            "recoveryPointId": f"e0-cli-point-{ordinal}-{suffix}",
            "clusterIdentity": cluster_id, "objectKind": "postgresql",
            "namespace": None, "objectName": "e0-cli-db", "objectId": "e0-cli-object",
            "policyId": policy_id, "requestId": f"e0-cli-request-{suffix}",
            "runId": f"e0-cli-run-{suffix}", "targetId": config.target_id,
            "parametersSha256": hashlib.sha256(suffix.encode()).hexdigest(),
            "engineVersion": "smoke-1", "formatVersion": "age-fixture-1",
            "dataAt": timestamp, "completedAt": timestamp,
            "artifact": {
                "fileName": f"e0-cli-{suffix}.age", "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "encryption": "age", "recoveryKeyRef": "e0-key-v1",
            },
        }
        attempt = {
            "schemaVersion": "backup-run/v1beta1", "clusterIdentity": cluster_id,
            "policyId": policy_id, "requestId": point["requestId"],
            "runId": point["runId"], "objectKind": "postgresql",
            "objectId": "e0-cli-object", "namespace": None, "objectName": "e0-cli-db",
            "startedAt": timestamp, "endedAt": None, "status": "running",
            "errorCode": None, "recoveryPointId": None,
        }
        artifact = Path(directory) / point["artifact"]["fileName"]
        artifact.write_bytes(payload)
        publish_file_recovery_point(store, point, attempt, artifact)
        now_points.append(point)

    env = {
        "ATLAS_S3_ENDPOINT": config.endpoint,
        "ATLAS_S3_BUCKET": config.bucket,
        "ATLAS_S3_ACCESS_KEY": config.access_key,
        "ATLAS_S3_SECRET_KEY": config.secret_key,
        "ATLAS_S3_REGION": config.region,
        "ATLAS_S3_TARGET_ID": config.target_id,
        "ATLAS_S3_INSECURE_LAB_HTTP": "1",
    }
    base = dict(action="protection-retention-preview", policy_dir=str(policy_dir),
                retention_plan_dir=str(plan_dir), retention_cluster_identity=cluster_id,
                retention_policy_id=policy_id, retention_plan_id=None, retention_confirm=None)
    output = io.StringIO()
    with patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(output):
        if protection_retention.perform(
            SimpleNamespace(**base), lambda key, *values: key
        ) != 0:
            raise RuntimeError("06 retention preview command failed against live S3")
    preview = json.loads(output.getvalue())
    if ([row["recoveryPointId"] for row in preview["actions"]]
            != [now_points[0]["recoveryPointId"]]):
        raise RuntimeError("06 CLI preview selected an unexpected recovery point")

    output = io.StringIO()
    with patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(output):
        execute_args = dict(base, action="protection-retention-execute",
                            retention_plan_id=preview["planId"],
                            retention_confirm=preview["confirmation"])
        if protection_retention.perform(
            SimpleNamespace(**execute_args), lambda key, *values: key
        ) != 0:
            raise RuntimeError("06 retention confirmation command failed against live S3")
    result = json.loads(output.getvalue())
    if result["deletedRecoveryPointIds"] != [now_points[0]["recoveryPointId"]]:
        raise RuntimeError("06 CLI cleanup deleted an unexpected point")

    remaining = [point for point in discover_recovery_points(store, cluster_id)
                 if point["policyId"] == policy_id]
    if {point["recoveryPointId"] for point in remaining} != {
        point["recoveryPointId"] for point in now_points[1:]
    }:
        raise RuntimeError("06 CLI cleanup did not retain exactly the two newest points")
    latest = select_recovery_point(remaining, "postgresql", "e0-cli-db")
    fetched = Path(directory) / "after-cli-retention.age"
    retrieve_file_recovery_point(store, latest, fetched)
    if fetched.read_bytes() != payload:
        raise RuntimeError("last CLI-retained recovery point was not retrievable")


def main():
    env = dict(os.environ)
    env["ATLAS_S3_BUCKET"] = "atlas-e0-" + secrets.token_hex(6)
    env["ATLAS_S3_TARGET_ID"] = "e0-rustfs"
    config = S3Config.from_env(env)
    store = S3Store(config)
    suffix = secrets.token_hex(6)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = b"AGE-ENCRYPTED-E0-S3-ADAPTER-SMOKE"
    digest = hashlib.sha256(payload).hexdigest()
    manifest = {
        "schemaVersion": "recovery-point/v1beta1",
        "recoveryPointId": "e0-point-" + suffix,
        "clusterIdentity": "cluster-lab-0001",
        "objectKind": "postgresql",
        "namespace": None,
        "objectName": "e0-smoke-db",
        "objectId": "e0-db-" + suffix,
        "policyId": "e0-smoke",
        "requestId": "e0-request-" + suffix,
        "runId": "e0-run-" + suffix,
        "targetId": config.target_id,
        "parametersSha256": hashlib.sha256(b"e0-params").hexdigest(),
        "engineVersion": "smoke-1",
        "formatVersion": "age-fixture-1",
        "dataAt": now,
        "completedAt": now,
        "artifact": {"fileName": "sample.dump.age", "size": len(payload),
                     "sha256": digest, "encryption": "age",
                     "recoveryKeyRef": "e0-key-v1"},
    }
    attempt = {
        "schemaVersion": "backup-run/v1beta1",
        "clusterIdentity": manifest["clusterIdentity"],
        "policyId": manifest["policyId"],
        "requestId": manifest["requestId"],
        "runId": manifest["runId"],
        "objectKind": manifest["objectKind"],
        "objectId": manifest["objectId"],
        "namespace": None,
        "objectName": manifest["objectName"],
        "startedAt": now,
        "endedAt": None,
        "status": "running",
        "errorCode": None,
        "recoveryPointId": None,
    }
    with tempfile.TemporaryDirectory(prefix="atlas-s3-smoke-") as directory:
        artifact = Path(directory) / manifest["artifact"]["fileName"]
        artifact.write_bytes(payload)
        store.create_bucket()
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(
                    lambda _: publish_file_recovery_point(store, manifest, attempt, artifact), range(2)
                ))
            states = sorted(row[0] for row in results)
            if states != ["published", "replay"]:
                raise RuntimeError("concurrent conditional publication did not elect one winner")
            points = discover_recovery_points(store, manifest["clusterIdentity"])
            if len(points) != 1 or points[0] != manifest:
                raise RuntimeError("completed marker discovery returned an unexpected result")
            selected = select_recovery_point(points, manifest["objectKind"],
                                             manifest["objectName"], manifest["namespace"],
                                             manifest["objectId"])
            downloaded = Path(directory) / "recovered.age"
            retrieve_file_recovery_point(store, selected, downloaded)
            if downloaded.read_bytes() != payload or downloaded.stat().st_mode & 0o777 != 0o600:
                raise RuntimeError("private artifact retrieval or byte validation failed")

            interrupted_manifest = dict(manifest)
            interrupted_manifest.update(
                recoveryPointId="e0-interrupted-" + suffix,
                requestId="e0-interrupted-request-" + suffix,
                runId="e0-interrupted-run-" + suffix,
            )
            interrupted_attempt = dict(
                attempt, requestId=interrupted_manifest["requestId"],
                runId=interrupted_manifest["runId"],
            )
            try:
                publish_file_recovery_point(
                    InterruptArtifactUpload(store), interrupted_manifest,
                    interrupted_attempt, artifact,
                )
            except OperationError as exc:
                if exc.key != "ops.protection.s3_unavailable":
                    raise
            else:
                raise RuntimeError("interrupted artifact upload was published as complete")
            points_after_interruption = discover_recovery_points(
                store, manifest["clusterIdentity"]
            )
            if points_after_interruption != (manifest,):
                raise RuntimeError("an interrupted upload hid or replaced the prior recovery point")
            selected_after_interruption = select_recovery_point(
                points_after_interruption, manifest["objectKind"], manifest["objectName"],
                manifest["namespace"], manifest["objectId"],
            )
            after_interruption = Path(directory) / "after-interruption.age"
            retrieve_file_recovery_point(store, selected_after_interruption, after_interruption)
            if hashlib.sha256(after_interruption.read_bytes()).hexdigest() != digest:
                raise RuntimeError("prior recovery point was not retrievable after interrupted upload")

            bad_credentials = S3Config(config.endpoint, config.bucket,
                                       config.access_key + "x", config.secret_key,
                                       config.region, config.session_token, config.target_id)
            try:
                discover_recovery_points(S3Store(bad_credentials), manifest["clusterIdentity"])
            except OperationError as exc:
                if exc.key != "ops.protection.s3_credentials":
                    raise
            else:
                raise RuntimeError("invalid S3 credentials were not rejected")
            artifact_key = (f"{manifest['clusterIdentity']}/{manifest['policyId']}/"
                            f"{manifest['recoveryPointId']}/{manifest['runId']}/"
                            f"{manifest['artifact']['fileName']}")
            if hashlib.sha256(store.get(artifact_key)).hexdigest() != digest:
                raise RuntimeError("stored artifact digest differs from the manifest")
            store.delete(artifact_key)
            try:
                retrieve_file_recovery_point(store, selected, Path(directory) / "missing.age")
            except OperationError as exc:
                if exc.key != "ops.protection.s3_artifact_missing":
                    raise
            else:
                raise RuntimeError("missing S3 artifact was not reported")
            store.put_bytes(artifact_key, b"corrupted artifact")
            try:
                retrieve_file_recovery_point(store, selected, Path(directory) / "corrupted.age")
            except OperationError as exc:
                if exc.key != "ops.protection.integrity":
                    raise
            else:
                raise RuntimeError("corrupted S3 artifact passed integrity validation")

            uncertain_manifest = dict(manifest)
            uncertain_manifest.update(
                recoveryPointId="e0-unknown-" + suffix,
                requestId="e0-unknown-request-" + suffix,
                runId="e0-unknown-run-" + suffix,
            )
            uncertain_attempt = dict(attempt, requestId=uncertain_manifest["requestId"],
                                     runId=uncertain_manifest["runId"])
            uncertain_artifact = (f"{uncertain_manifest['clusterIdentity']}/"
                                  f"{uncertain_manifest['policyId']}/"
                                  f"{uncertain_manifest['recoveryPointId']}/"
                                  f"{uncertain_manifest['runId']}/"
                                  f"{uncertain_manifest['artifact']['fileName']}")
            dropper = DropOneMarkerReceipt(store)
            try:
                publish_file_recovery_point(dropper, uncertain_manifest,
                                            uncertain_attempt, artifact)
            except OperationError as exc:
                if exc.key != "ops.protection.publication_unknown":
                    raise
            else:
                raise RuntimeError("simulated lost completion receipt was not reported as unknown")
            retry = dict(uncertain_attempt, runId="e0-retry-" + suffix,
                         status="running", endedAt=None, errorCode=None, recoveryPointId=None)
            state, recovered = publish_file_recovery_point(
                store, uncertain_manifest, retry, artifact
            )
            if state != "replay" or recovered["recoveryPointId"] != uncertain_manifest["recoveryPointId"]:
                raise RuntimeError("retry after dropped receipt did not find the original completion marker")
            points = discover_recovery_points(store, manifest["clusterIdentity"])
            if len(points) != 2:
                raise RuntimeError("expected two published completion markers after retry")
            if uncertain_artifact not in {item.key for item in store.list("")[0]}:
                raise RuntimeError("the recovery artifact for the uncertain publication is missing")
            run_p2_live_scenarios(store, config, directory, payload)
            points = discover_recovery_points(store, manifest["clusterIdentity"])
            if len(points) != 4:
                raise RuntimeError("expected four completed points including P2 live executions")
            run_retention_live_scenario(store, config, directory, payload)
            run_retention_cli_live_scenario(store, config, directory, payload)
            print("RustFS live S3 smoke passed: conditional publication, interrupted upload preserves prior point, P2 concurrency and lost-receipt retry, policy-scoped retention preview/cleanup/resume, live 06 retention command preview/confirmation/cleanup, discovery, selection, private verified retrieval")
        finally:
            token = None
            while True:
                page, token = store.list("", token)
                for item in page:
                    store.delete(item.key)
                if token is None:
                    break
            store.delete_bucket()


if __name__ == "__main__":
    main()
