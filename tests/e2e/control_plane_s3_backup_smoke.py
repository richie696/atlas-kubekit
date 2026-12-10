#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run one real C1 -> P2 -> K1-P publication on the source control plane."""
import argparse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid
from urllib.request import urlopen

from scripts.operations import backup
from scripts.operations.models import OperationError
from scripts.operations.protection.backup_execution import (
    BackupExecution,
    RunHistory,
    S3RecoveryPointAdapter,
)
from scripts.operations.protection.control_plane_backup import (
    FORMAT_VERSION,
    ControlPlaneBackupEngine,
    backup_facts,
    parameters_sha256,
)
from scripts.operations.protection.identity import public_id
from scripts.operations.protection.recovery_point import read_manifest
from scripts.operations.protection.s3_recovery_points import discover_recovery_points
from scripts.operations.protection.s3_store import S3Config, S3Store


EXPECTED_HOST = "cp1"
EXPECTED_ADDRESS = "10.20.1.23"
_ACTIVE_CLEANUP = []
_STAGE = "startup"
_SAFE_RUNTIME_ERRORS = {
    "root-required", "source-kubeconfig-invalid", "wrong-source-host",
    "wrong-source-address", "wrong-source-role", "age-key-generation-failed",
    "age-recipient-invalid", "unique-s3-test-namespace-occupied",
    "published-recovery-point-not-unique", "remote-marker-and-original-attempt-disagree",
    "control-plane-artifact-path-disagrees", "decrypted-control-plane-assertion-failed",
    "s3-secret-in-p2-history",
    "s3-cleanup-pagination-loop", "s3-test-cleanup-incomplete",
    "s3-test-cleanup-failed",
    "formal-06-runtime-output-contains-secret", "formal-06-runtime-backup-failed",
    "formal-06-runtime-history-mismatch", "formal-06-runtime-catalog-mismatch",
    "formal-06-runtime-content-mismatch", "formal-06-runtime-state-contains-secret",
    "s3-readiness-failed", "s3-clock-skew",
}


class EphemeralRecipient:
    def __init__(self, recipient):
        self.recipient = recipient

    def resolve(self, recovery_key_ref):
        return self.recipient


class CountingEngine:
    def __init__(self, delegate):
        self.delegate = delegate
        self.calls = 0
        self.artifact = None

    def execute(self, request, run_id):
        self.calls += 1
        result = self.delegate.execute(request, run_id)
        self.artifact = result[1]
        return result


class LostPublicationReceipt:
    """Drop one successful response after the marker is durably published."""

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


def _config_from_stdin():
    raw = json.load(sys.stdin)
    if not isinstance(raw, dict):
        raise RuntimeError("invalid-s3-config")
    env = {
        "ATLAS_S3_ENDPOINT": raw.get("endpoint", ""),
        "ATLAS_S3_BUCKET": raw.get("bucket", ""),
        "ATLAS_S3_TARGET_ID": raw.get("targetId", ""),
        "ATLAS_S3_ACCESS_KEY": raw.get("accessKey", ""),
        "ATLAS_S3_SECRET_KEY": raw.get("secretKey", ""),
        "ATLAS_S3_REGION": raw.get("region", "us-east-1"),
    }
    if raw.get("sessionToken"):
        env["ATLAS_S3_SESSION_TOKEN"] = raw["sessionToken"]
    if raw.get("insecureLabHttp") is True:
        env["ATLAS_S3_INSECURE_LAB_HTTP"] = "1"
    config = S3Config.from_env(env)
    if config.endpoint != "http://10.20.1.21:9000" or config.bucket != "atlas-e0-temporary":
        raise RuntimeError("unexpected-s3-test-target")
    return config


def _clear_prefix(store, prefix):
    token = None
    seen = set()
    while True:
        rows, next_token = store.list(prefix, token)
        for row in rows:
            store.delete(row.key)
        if not next_token:
            return
        if next_token in seen:
            raise RuntimeError("s3-cleanup-pagination-loop")
        seen.add(next_token)
        token = next_token


def _validate_s3_server_clock(response_date, *, now=None, max_skew_seconds=900):
    if not response_date:
        raise RuntimeError("s3-readiness-failed")
    try:
        server_time = parsedate_to_datetime(response_date)
    except (TypeError, ValueError, OverflowError):
        raise RuntimeError("s3-readiness-failed") from None
    if server_time.tzinfo is None:
        raise RuntimeError("s3-readiness-failed")
    local_time = now or datetime.now(timezone.utc)
    if local_time.tzinfo is None:
        raise ValueError("local clock must be timezone-aware")
    skew = abs((server_time.astimezone(timezone.utc)
                - local_time.astimezone(timezone.utc)).total_seconds())
    if skew > max_skew_seconds:
        raise RuntimeError("s3-clock-skew")


def _check_s3_readiness_and_clock(endpoint, *, now=None):
    try:
        with urlopen(endpoint.rstrip("/") + "/health/ready", timeout=5) as response:
            if response.status != 200:
                raise RuntimeError("s3-readiness-failed")
            _validate_s3_server_clock(response.headers.get("Date"), now=now)
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("s3-readiness-failed") from None


def _check_source():
    if os.geteuid() != 0:
        raise RuntimeError("root-required")
    if Path("/etc/kubernetes/admin.conf").is_symlink() or not Path("/etc/kubernetes/admin.conf").is_file():
        raise RuntimeError("source-kubeconfig-invalid")
    if subprocess.check_output(["hostname", "-s"], text=True).strip() != EXPECTED_HOST:
        raise RuntimeError("wrong-source-host")
    addresses = subprocess.check_output(["hostname", "-I"], text=True).split()
    if EXPECTED_ADDRESS not in addresses:
        raise RuntimeError("wrong-source-address")
    facts = backup_facts()
    if facts.get("role") != "cp" or not isinstance(facts.get("identityFingerprint"), str):
        raise RuntimeError("wrong-source-role")
    return facts


def _run_protection_runtime_cli(*, root, config, store, facts, cluster_identity,
                                etcd_version, identity, recipient):
    """Exercise the official 06 P4/U1 path with an isolated C1 policy."""
    global _STAGE
    from scripts.operations.protection.policy import PolicyStore
    from scripts.operations.protection.reference_store import ProtectedReferenceStore
    from scripts.operations.protection.run_history import RunHistory

    scope = uuid.uuid4().hex
    policy_id = "e0-cp-p4-" + scope
    request_id = "req-" + scope
    recovery_key_ref = "age/e0-cp-p4-" + scope + "@v1"
    credential_ref = "secret://s3/e0-cp-p4-" + scope + "@v1"
    public_id(policy_id)
    public_id(request_id)
    artifact_prefix = f"{cluster_identity}/{policy_id}/"
    marker_prefix = f"requests/{cluster_identity}/{request_id}.json"
    if store.list(marker_prefix)[0] or store.list(artifact_prefix)[0]:
        raise RuntimeError("unique-s3-test-namespace-occupied")
    _ACTIVE_CLEANUP.append((store, marker_prefix, artifact_prefix))

    profile_dir = root / "p4-profiles"
    policy_dir = root / "p4-policies"
    history_dir = root / "p4-history"
    artifact_dir = root / "p4-artifacts"
    references = ProtectedReferenceStore(profile_dir)
    references.save_s3_credential(
        credential_ref, access_key=config.access_key, secret_key=config.secret_key,
        session_token=config.session_token,
    )
    references.save_age_recipient(recovery_key_ref, recipient=recipient)
    references.save_target(
        config.target_id, endpoint=config.endpoint, bucket=config.bucket,
        region=config.region, credential_ref=credential_ref, allow_private_http=True,
    )
    PolicyStore(policy_dir).save({
        "schemaVersion": "backup-policy/v1beta2", "policyId": policy_id,
        "clusterIdentity": cluster_identity, "objectKind": "control-plane",
        "objectId": "primary-control-plane", "namespace": None,
        "objectName": "source-control-plane", "periodSeconds": 3600,
        "retentionCount": 2, "targetId": config.target_id,
        "credentialRef": credential_ref, "sourceConfigRef": None,
        "recoveryKeyRef": recovery_key_ref, "enabled": True,
    })
    command = [
        "bash", str(Path(__file__).resolve().parents[2] / "06-maintain-cluster.sh"),
        "--lang", "en", "--protection-backup-run",
        "--policy-cluster-identity", cluster_identity, "--policy-id", policy_id,
        "--request-id", request_id, "--policy-dir", str(policy_dir),
        "--protection-history-dir", str(history_dir), "--profile-dir", str(profile_dir),
        "--protection-artifact-dir", str(artifact_dir), "--output-dir", str(root / "p4-reports"),
    ]
    _STAGE = "formal-06-p4-execution"
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=180, check=False)
    output = result.stdout + result.stderr
    secrets = tuple(filter(None, (config.access_key, config.secret_key, config.session_token)))
    if any(secret in output for secret in secrets):
        raise RuntimeError("formal-06-runtime-output-contains-secret")
    match = re.search(
        rf"Backup state: published; request ID: {re.escape(request_id)}; "
        r"recovery point: ([A-Za-z0-9][A-Za-z0-9._-]{0,127})\. Reuse this request ID", output)
    attempts = RunHistory(history_dir).attempts(cluster_identity, request_id)
    if result.returncode != 0 or match is None:
        if attempts:
            print(json.dumps({"formal06ExitCode": result.returncode,
                              "backupStatus": attempts[-1]["status"],
                              "backupErrorCode": attempts[-1]["errorCode"]}), file=sys.stderr)
        raise RuntimeError("formal-06-runtime-backup-failed")
    recovery_point_id = match.group(1)

    if (len(attempts) != 1 or attempts[0]["status"] != "published"
            or attempts[0]["recoveryPointId"] != recovery_point_id):
        raise RuntimeError("formal-06-runtime-history-mismatch")
    points = [point for point in discover_recovery_points(store, cluster_identity)
              if point["recoveryPointId"] == recovery_point_id]
    if len(points) != 1 or points[0]["policyId"] != policy_id:
        raise RuntimeError("formal-06-runtime-catalog-mismatch")
    point = read_manifest(points[0])
    if point["runId"] != attempts[0]["runId"]:
        raise RuntimeError("formal-06-runtime-catalog-mismatch")
    backup_directory = artifact_dir / ("backup-" + point["runId"])
    artifact = backup_directory / point["artifact"]["fileName"]
    expected_kubernetes_version = facts.get("versions", {}).get("kubernetes")
    envelope = backup.verify_backup(backup_directory, identity)
    if (envelope.get("scope") != "control-plane"
            or envelope.get("clusterIdentity") != cluster_identity
            or envelope.get("sourceFingerprint") != facts["identityFingerprint"]
            or envelope.get("etcdVersion") != etcd_version
            or envelope.get("kubernetesVersion") != expected_kubernetes_version
            or envelope.get("etcdStatus", {}).get("revision", 0) <= 0
            or point["artifact"]["recoveryKeyRef"] != recovery_key_ref
            or point["requestId"] != request_id
            or not artifact.is_file() or artifact.is_symlink()
            or artifact.stat().st_size != point["artifact"]["size"]
            or hashlib.sha256(artifact.read_bytes()).hexdigest()
            != point["artifact"]["sha256"]):
        raise RuntimeError("formal-06-runtime-content-mismatch")
    for path in (history_dir / "backup-runs.sqlite", *policy_dir.glob("*.json")):
        payload = path.read_bytes()
        if any(secret.encode() in payload for secret in secrets):
            raise RuntimeError("formal-06-runtime-state-contains-secret")
    return {
        "formal06P4U1": "passed", "formal06RequestId": request_id,
        "formal06RecoveryPointId": recovery_point_id,
        "formal06HistoryAndCatalogMatch": True,
        "formal06DecryptedControlPlaneContentVerified": True,
        "formal06PolicyAndHistoryContainNoS3Secret": True,
    }


def _run(*, protection_runtime_cli=False):
    global _ACTIVE_CLEANUP, _STAGE
    _STAGE = "read-s3-config"
    config = _config_from_stdin()
    _STAGE = "source-preflight"
    facts = _check_source()
    cluster_identity = backup.cluster_identity()
    backup.ensure_etcd_tools()
    etcd_version = backup.etcd_version()
    scope = uuid.uuid4().hex
    policy_id = "e0-cp-s3-" + scope
    request_id = "request-" + scope
    recovery_key_ref = "e0-cp-key-" + scope
    for value in (policy_id, request_id, recovery_key_ref):
        public_id(value)
    request = {
        "clusterIdentity": cluster_identity,
        "policyId": policy_id,
        "requestId": request_id,
        "objectKind": "control-plane",
        "objectId": "primary-control-plane",
        "namespace": None,
        "objectName": "source-control-plane",
        "targetId": config.target_id,
        "parametersSha256": parameters_sha256(recovery_key_ref),
        "engineVersion": "etcd-" + etcd_version.replace(".", "-"),
        "formatVersion": FORMAT_VERSION,
    }
    store = S3Store(config)
    _STAGE = "s3-clock-preflight"
    _check_s3_readiness_and_clock(config.endpoint)
    marker_prefix = f"requests/{cluster_identity}/{request_id}.json"
    artifact_prefix = f"{cluster_identity}/{policy_id}/"
    if store.list(marker_prefix)[0] or store.list(artifact_prefix)[0]:
        raise RuntimeError("unique-s3-test-namespace-occupied")
    _ACTIVE_CLEANUP.append((store, marker_prefix, artifact_prefix))

    _STAGE = "age-key-generation"
    with tempfile.TemporaryDirectory(prefix="atlas-kubekit-b1-", dir="/tmp") as temporary:
        root = Path(temporary)
        os.chmod(root, 0o700)
        identity = root / "age-identity.txt"
        generated = subprocess.run(
            ["age-keygen", "-o", str(identity)], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if generated.returncode != 0 or not identity.is_file() or identity.is_symlink():
            raise RuntimeError("age-key-generation-failed")
        identity.chmod(0o600)
        public = subprocess.run(
            ["age-keygen", "-y", str(identity)], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False,
        )
        recipient = public.stdout.strip()
        if public.returncode != 0 or not re.fullmatch(r"age1[0-9a-z]{20,150}", recipient):
            raise RuntimeError("age-recipient-invalid")

        engine = CountingEngine(ControlPlaneBackupEngine(
            root / "artifacts", recovery_key_ref, EphemeralRecipient(recipient),
            facts_provider=lambda: facts,
        ))
        history = RunHistory(root / "history")
        publisher = LostPublicationReceipt(S3RecoveryPointAdapter(store))
        coordinator = BackupExecution(history, engine, publisher)
        _STAGE = "first-p2-execution"
        first = coordinator.execute(request)
        if first["state"] != "publication-unknown":
            raise RuntimeError("first-p2-state-" + first["state"] + "-" + str(first["record"]["errorCode"]))
        _STAGE = "p2-lost-receipt-retry"
        second = coordinator.execute(request)
        attempts = history.attempts(cluster_identity, request_id)
        if (second["state"] != "published" or not second["replayed"]
                or engine.calls != 1
                or [row["status"] for row in attempts] != ["publication-unknown", "published"]
                or attempts[0]["recoveryPointId"] is not None
                or attempts[1]["recoveryPointId"] != second["recoveryPoint"]["recoveryPointId"]):
            raise RuntimeError("p2-retry-" + second["state"] + "-" + str(second["record"]["errorCode"]))

        _STAGE = "remote-marker-discovery"
        points = [point for point in discover_recovery_points(store, cluster_identity)
                  if point["requestId"] == request_id]
        if len(points) != 1:
            raise RuntimeError("published-recovery-point-not-unique")
        point = read_manifest(points[0])
        if (point != second["recoveryPoint"] or point["policyId"] != policy_id
                or point["runId"] != attempts[0]["runId"]
                or point["artifact"]["recoveryKeyRef"] != recovery_key_ref):
            raise RuntimeError("remote-marker-and-original-attempt-disagree")

        artifact = engine.artifact
        if artifact is None or artifact.name != point["artifact"]["fileName"]:
            raise RuntimeError("control-plane-artifact-path-disagrees")
        _STAGE = "decrypt-and-content-validation"
        envelope = backup.verify_backup(artifact.parent, identity)
        if (envelope.get("scope") != "control-plane"
                or envelope.get("clusterIdentity") != cluster_identity
                or envelope.get("runId") != point["runId"]
                or envelope.get("sourceFingerprint") != facts["identityFingerprint"]
                or envelope.get("etcdVersion") != etcd_version
                or envelope.get("etcdStatus", {}).get("revision", 0) <= 0
                or envelope.get("coverage") != {
                    "configuration": True, "etcd": True,
                    "volumes": False, "applications": False,
                }
                or not any(item.get("path") == "snapshot.db" for item in envelope.get("files", []))):
            raise RuntimeError("decrypted-control-plane-assertion-failed")
        if any(secret.encode() in history.path.read_bytes()
               for secret in (config.access_key, config.secret_key)):
            raise RuntimeError("s3-secret-in-p2-history")
        result = {
            "result": "passed",
            "clusterIdentity": cluster_identity,
            "requestId": request_id,
            "runId": point["runId"],
            "recoveryPointId": point["recoveryPointId"],
            "etcdVersion": etcd_version,
            "etcdRevision": envelope["etcdStatus"]["revision"],
            "artifactBytes": point["artifact"]["size"],
            "artifactSha256": point["artifact"]["sha256"],
            "remoteMarkerMatchesP2History": True,
            "lostReceiptRetryDidNotRepeatSnapshot": True,
            "decryptedCoverageVerified": True,
            "privateTemporaryArtifactsRemoved": True,
        }
        if protection_runtime_cli:
            result.update(_run_protection_runtime_cli(
                root=root, config=config, store=store, facts=facts,
                cluster_identity=cluster_identity, etcd_version=etcd_version,
                identity=identity, recipient=recipient,
            ))

    return result


def main():
    global _STAGE, _ACTIVE_CLEANUP
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protection-runtime-cli", action="store_true",
                        help="also execute a persisted policy through official 06 P4/U1")
    args = parser.parse_args()
    result = None
    failure = None
    try:
        result = _run(protection_runtime_cli=args.protection_runtime_cli)
    except Exception as error:
        failure = error
    global _ACTIVE_CLEANUP
    if _ACTIVE_CLEANUP:
        try:
            for store, marker_prefix, artifact_prefix in reversed(_ACTIVE_CLEANUP):
                _clear_prefix(store, marker_prefix)
                _clear_prefix(store, artifact_prefix)
                if store.list(marker_prefix)[0] or store.list(artifact_prefix)[0]:
                    raise RuntimeError("s3-test-cleanup-incomplete")
        except Exception:
            failure = RuntimeError("s3-test-cleanup-failed")
            _STAGE = "s3-cleanup"
        finally:
            _ACTIVE_CLEANUP = []
    if failure is not None:
        key = getattr(failure, "key", None)
        if (not key and isinstance(failure, RuntimeError) and failure.args
                and failure.args[0] in _SAFE_RUNTIME_ERRORS):
            key = failure.args[0]
        print(json.dumps({"result": "failed", "stage": _STAGE,
                          "error": key or type(failure).__name__}, sort_keys=True))
        raise SystemExit(1)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
