#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Publish and remove one encrypted, isolated S3 recovery-point fixture."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import uuid
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.operations.protection.backup_run import read_run
from scripts.operations.protection.recovery_point import read_manifest
from scripts.operations.protection.s3_recovery_points import publish_file_recovery_point
from scripts.operations.protection.s3_store import S3Config, S3Store


def load_config(path=None, value=None):
    if value is None:
        if path == "-":
            value = json.load(sys.stdin)
        else:
            source = Path(path)
            if source.is_symlink() or source.stat().st_mode & 0o077:
                raise RuntimeError("s3-config-file-permissions")
            value = json.loads(source.read_text(encoding="utf-8"))
    env = {
        "ATLAS_S3_ENDPOINT": value["endpoint"],
        "ATLAS_S3_BUCKET": value["bucket"],
        "ATLAS_S3_ACCESS_KEY": value["accessKey"],
        "ATLAS_S3_SECRET_KEY": value["secretKey"],
        "ATLAS_S3_TARGET_ID": value["targetId"],
        "ATLAS_S3_REGION": value.get("region", "us-east-1"),
    }
    if value.get("insecureLabHttp"):
        env["ATLAS_S3_INSECURE_LAB_HTTP"] = "1"
    return S3Store(S3Config.from_env(env))


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def publish(args):
    store = load_config(args.s3_config_file)
    # This fixture uses the dedicated E0 bucket. CreateBucket is idempotent for
    # its owner, so reruns also work after the standalone S3 smoke removes it.
    store.create_bucket()
    token = uuid.uuid4().hex
    private = Path(args.private_directory)
    private.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.chmod(private, 0o700)
    identity = private / "age-identity.txt"
    plaintext = private / "payload.txt"
    artifact = private / "payload.tar.age"
    point_id = "rp-e0-manager-catalog-" + token
    cluster_id = "e0-manager-cluster-" + token
    policy_id = "e0-manager-policy-" + token
    request_id = "e0-manager-request-" + token
    run_id = "e0-manager-run-" + token
    object_id = "e0-manager-object-" + token
    key_ref = "e0-manager-key-" + token
    try:
        keygen = subprocess.run(["age-keygen", "-o", str(identity)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if keygen.returncode != 0 or identity.is_symlink() or not identity.is_file():
            raise RuntimeError("age-keygen-failed")
        os.chmod(identity, 0o600)
        recipient_result = subprocess.run(["age-keygen", "-y", str(identity)],
                                          stdin=subprocess.DEVNULL, capture_output=True,
                                          text=True, check=False)
        recipient = recipient_result.stdout.strip()
        if recipient_result.returncode != 0 or not recipient.startswith("age1"):
            raise RuntimeError("age-recipient-invalid")
        payload = ("Atlas KubeKit isolated manager recovery catalog fixture " + token + "\n").encode()
        payload_sha = hashlib.sha256(payload).hexdigest()
        plaintext.write_bytes(payload)
        os.chmod(plaintext, 0o600)
        encrypted = subprocess.run(["age", "-r", recipient, "-o", str(artifact), str(plaintext)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, check=False)
        if encrypted.returncode != 0 or artifact.is_symlink() or not artifact.is_file():
            raise RuntimeError("age-encryption-failed")
        os.chmod(artifact, 0o600)
        artifact_size = artifact.stat().st_size
        artifact_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
        now = timestamp()
        manifest = read_manifest({
            "schemaVersion": "recovery-point/v1beta1",
            "recoveryPointId": point_id,
            "clusterIdentity": cluster_id,
            "objectKind": "postgresql",
            "namespace": None,
            "objectName": "atlas-e0-orders",
            "objectId": object_id,
            "policyId": policy_id,
            "requestId": request_id,
            "runId": run_id,
            "targetId": store.target_id,
            "parametersSha256": hashlib.sha256(token.encode()).hexdigest(),
            "engineVersion": "postgresql-16-15",
            "formatVersion": "pg-custom-age-v1",
            "dataAt": now,
            "completedAt": now,
            "artifact": {
                "fileName": artifact.name,
                "size": artifact_size,
                "sha256": artifact_sha,
                "encryption": "age",
                "recoveryKeyRef": key_ref,
            },
        })
        attempt = read_run({
            "schemaVersion": "backup-run/v1beta1",
            "clusterIdentity": cluster_id,
            "policyId": policy_id,
            "requestId": request_id,
            "runId": run_id,
            "objectKind": "postgresql",
            "objectId": object_id,
            "namespace": None,
            "objectName": "atlas-e0-orders",
            "startedAt": now,
            "endedAt": None,
            "status": "running",
            "errorCode": None,
            "recoveryPointId": None,
        })
        state = {
            "clusterIdentity": cluster_id,
            "recoveryPointId": point_id,
            "objectId": object_id,
            "objectName": "atlas-e0-orders",
            "artifactSha256": artifact_sha,
            "artifactSize": artifact_size,
            "plaintextSha256": payload_sha,
            "recoveryKeyRef": key_ref,
            "markerKey": "requests/" + cluster_id + "/" + request_id + ".json",
            "artifactKey": "/".join((cluster_id, policy_id, point_id, run_id, artifact.name)),
        }
        publish_file_recovery_point(store, manifest, attempt, artifact)
        state_path = Path(args.state_file)
        state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        os.chmod(state_path, 0o600)
        print(json.dumps({key: state[key] for key in (
            "clusterIdentity", "recoveryPointId", "objectId", "objectName",
            "artifactSha256", "artifactSize", "plaintextSha256", "recoveryKeyRef",
        )}, sort_keys=True))
    except Exception:
        # If publication was interrupted after the object write, remove only this unique prefix.
        try:
            store.delete("requests/" + cluster_id + "/" + request_id + ".json")
            store.delete("/".join((cluster_id, policy_id, point_id, run_id, artifact.name)))
        except Exception:
            pass
        raise


def cleanup(args):
    state_path = Path(args.state_file)
    if not state_path.exists():
        return
    if state_path.is_symlink() or state_path.stat().st_mode & 0o077:
        raise RuntimeError("fixture-state-file-permissions")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    store = load_config(args.s3_config_file)
    store.delete(state["markerKey"])
    store.delete(state["artifactKey"])
    state_path.unlink()
    if args.private_directory:
        import shutil
        shutil.rmtree(args.private_directory)
    print("Temporary manager recovery catalog point removed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("publish", "cleanup"), required=True)
    config_group = parser.add_mutually_exclusive_group(required=True)
    config_group.add_argument("--s3-config-file")
    config_group.add_argument("--s3-config-stdin", action="store_true")
    parser.add_argument("--private-directory", required=True)
    parser.add_argument("--state-file", required=True)
    args = parser.parse_args()
    args.s3_config_file = "-" if args.s3_config_stdin else args.s3_config_file
    if args.action == "publish":
        publish(args)
    else:
        cleanup(args)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("[FAIL] " + (error.key if hasattr(error, "key") else str(error)), file=__import__("sys").stderr)
        raise SystemExit(1)
