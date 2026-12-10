# SPDX-License-Identifier: MIT
"""Create, age-decrypt, and inspect one real kubeadm control-plane backup."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from scripts.operations import backup
from scripts.operations.protection.control_plane_backup import (
    FORMAT_VERSION,
    ControlPlaneBackupEngine,
    parameters_sha256,
)
from scripts.operations.protection.identity import public_id
from scripts.operations.protection.recovery_point import read_manifest
from scripts.operations.protection.control_plane_backup import backup_facts


EXPECTED_HOST = "cp1"
EXPECTED_ADDRESS = "10.20.1.23"


class EphemeralRecipient:
    def __init__(self, recipient):
        self.recipient = recipient

    def resolve(self, recovery_key_ref):
        return self.recipient


def require_source_identity():
    if os.geteuid() != 0:
        raise RuntimeError("root-required")
    if Path("/etc/kubernetes/admin.conf").is_symlink():
        raise RuntimeError("unsafe-kubeconfig")
    if not Path("/etc/kubernetes/admin.conf").is_file():
        raise RuntimeError("kubeconfig-missing")
    if subprocess.check_output(["hostname", "-s"], text=True).strip() != EXPECTED_HOST:
        raise RuntimeError("wrong-host")
    addresses = subprocess.check_output(["hostname", "-I"], text=True).split()
    if EXPECTED_ADDRESS not in addresses:
        raise RuntimeError("wrong-address")
    facts = backup_facts()
    if facts.get("role") != "cp" or not isinstance(facts.get("identityFingerprint"), str):
        raise RuntimeError("wrong-node-role")
    return facts


def main():
    facts = require_source_identity()
    cluster_identity = backup.cluster_identity()
    backup.ensure_etcd_tools()
    etcd_version = backup.etcd_version()
    result = None
    with tempfile.TemporaryDirectory(
        prefix=".atlas-cp-backup-e2e-", dir=Path(__file__).resolve().parent
    ) as temp:
        root = Path(temp)
        identity = root / "age-identity.txt"
        keygen = subprocess.run(
            ["age-keygen", "-o", str(identity)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if keygen.returncode != 0 or not identity.is_file() or identity.is_symlink():
            raise RuntimeError("ephemeral-key-generation-failed")
        identity.chmod(0o600)
        recipient_result = subprocess.run(
            ["age-keygen", "-y", str(identity)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        recipient = recipient_result.stdout.strip()
        if recipient_result.returncode != 0 or not re.fullmatch(r"age1[0-9a-z]{20,150}", recipient):
            raise RuntimeError("ephemeral-key-validation-failed")

        recovery_key_ref = "e0-cp-smoke-" + uuid.uuid4().hex
        request_id = "e0-cp-request-" + uuid.uuid4().hex
        run_id = "e0-cp-run-" + uuid.uuid4().hex
        for value in (recovery_key_ref, request_id, run_id):
            public_id(value)
        request = {
            "clusterIdentity": cluster_identity,
            "policyId": "e0-cp-smoke",
            "requestId": request_id,
            "objectKind": "control-plane",
            "objectId": "e0-primary-control-plane",
            "namespace": None,
            "objectName": "e0-primary",
            "targetId": "e0-ephemeral-local",
            "parametersSha256": parameters_sha256(recovery_key_ref),
            "engineVersion": "etcd-" + etcd_version.replace(".", "-"),
            "formatVersion": FORMAT_VERSION,
        }
        engine = ControlPlaneBackupEngine(
            root / "artifacts",
            recovery_key_ref,
            EphemeralRecipient(recipient),
            facts_provider=lambda: facts,
        )
        point, artifact = engine.execute(request, run_id)
        envelope = backup.verify_backup(Path(artifact).parent, identity)
        if (
            envelope.get("scope") != "control-plane"
            or envelope.get("clusterIdentity") != cluster_identity
            or envelope.get("runId") != run_id
            or envelope.get("sourceFingerprint") != facts["identityFingerprint"]
            or envelope.get("etcdVersion") != etcd_version
            or envelope.get("kubernetesVersion") != facts.get("versions", {}).get("kubernetes")
            or envelope.get("etcdStatus", {}).get("revision", 0) <= 0
            or envelope.get("coverage") != {
                "configuration": True,
                "etcd": True,
                "volumes": False,
                "applications": False,
            }
            or not any(record.get("path") == "snapshot.db" for record in envelope.get("files", []))
        ):
            raise RuntimeError("decrypted-backup-assertion-failed")
        validated_point = read_manifest(point)
        if validated_point["artifact"]["sha256"] != backup.digest_file(artifact):
            raise RuntimeError("recovery-point-digest-mismatch")
        result = {
            "scope": "control-plane",
            "kubernetesVersion": envelope["kubernetesVersion"],
            "etcdVersion": etcd_version,
            "etcdRevision": envelope["etcdStatus"]["revision"],
            "artifactBytes": artifact.stat().st_size,
            "artifactSha256": backup.digest_file(artifact),
        }
    print(json.dumps({
        "result": "passed",
        **result,
        "privateTemporaryArtifactsRemoved": True,
    }, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        key = getattr(error, "key", None)
        print(json.dumps({
            "result": "failed",
            "error": key or (error.args[0] if isinstance(error, RuntimeError) else type(error).__name__),
        }, sort_keys=True))
        raise SystemExit(1)
