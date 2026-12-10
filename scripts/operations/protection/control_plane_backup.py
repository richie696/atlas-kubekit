# SPDX-License-Identifier: MIT
"""Adapter for the existing encrypted kubeadm control-plane backup engine."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Protocol

from .. import backup
from ..models import OperationError, fingerprint
from ..reporting import private_directory
from .backup_execution import read_request
from .identity import public_id, recovery_key_reference, utc_timestamp
from .recovery_point import RecoveryPointManifest, read_manifest


FORMAT_VERSION = "atlas-control-plane-age-v2"


class AgeRecipientResolver(Protocol):
    def resolve(self, recovery_key_ref: str) -> str:
        """Resolve a versioned public age recipient; never return private key material."""


def parameters_sha256(recovery_key_ref: str) -> str:
    """Fingerprint control-plane output options without including secret material."""
    recovery_key_reference(recovery_key_ref)
    return fingerprint({
        "scope": "control-plane",
        "formatVersion": FORMAT_VERSION,
        "recoveryKeyRef": recovery_key_ref,
        "coverage": {"configuration": True, "etcd": True, "volumes": False,
                     "applications": False},
    })


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


class ControlPlaneBackupEngine:
    """Translate the legacy local backup into the K1-P file-artifact contract."""

    def __init__(self, artifact_directory, recovery_key_ref: str,
                 recipients: AgeRecipientResolver, *, facts_provider=None, clock=_now):
        recovery_key_reference(recovery_key_ref)
        self.directory = private_directory(artifact_directory)
        self.recovery_key_ref = recovery_key_ref
        self.recipients = recipients
        self.facts_provider = facts_provider or backup_facts
        self.clock = clock

    def execute(self, request, run_id: str):
        request = read_request(request)
        public_id(run_id)
        if (request.get("objectKind") != "control-plane"
                or request.get("namespace") is not None
                or request.get("formatVersion") != FORMAT_VERSION
                or request.get("parametersSha256") != parameters_sha256(self.recovery_key_ref)):
            raise OperationError("ops.protection.request_conflict")

        try:
            recipient = self.recipients.resolve(self.recovery_key_ref)
        except Exception:
            raise OperationError("ops.protection.control_plane_config") from None
        if not isinstance(recipient, str) or not re.fullmatch(r"age1[0-9a-z]{20,150}", recipient):
            raise OperationError("ops.protection.control_plane_config")

        facts = self.facts_provider()
        if (facts.get("role") != "cp"
                or not isinstance(facts.get("versions"), dict)
                or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+",
                                    str(facts["versions"].get("kubernetes", "")))
                or backup.cluster_identity() != request["clusterIdentity"]):
            raise OperationError("ops.protection.request_conflict")
        # Resolve the version only after extracting the matching utilities from
        # the node's cached etcd image. create_backup() repeats this check while
        # holding its own operation lock before taking the actual snapshot.
        backup.ensure_etcd_tools()
        engine_version = "etcd-" + backup.etcd_version().replace(".", "-")
        if request.get("engineVersion") != engine_version:
            raise OperationError("ops.protection.request_conflict")
        output, _plan = backup.create_backup(
            self.directory,
            run_id=run_id,
            version=engine_version,
            created_at=self.clock(),
            facts=facts,
            scope="control-plane",
            recipient=recipient,
        )
        envelope_path = Path(output) / "backup.json"
        artifact_path = Path(output) / "payload.tar.age"
        try:
            envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
            payload = envelope["payload"]
            if (envelope.get("scope") != "control-plane"
                    or envelope.get("clusterIdentity") != request["clusterIdentity"]
                    or envelope.get("runId") != run_id
                    or envelope.get("toolVersion") != engine_version
                    or envelope.get("sourceFingerprint") != facts.get("identityFingerprint")
                    or payload.get("name") != artifact_path.name
                    or artifact_path.is_symlink()
                    or not artifact_path.is_file()
                    or payload.get("size") != artifact_path.stat().st_size
                    or payload.get("sha256") != backup.digest_file(artifact_path)):
                raise ValueError()
            data_at = utc_timestamp(envelope["createdAt"])
        except (OSError, ValueError, KeyError, TypeError):
            raise OperationError("ops.error.integrity") from None

        data_at_text = data_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
        completed_at = self.clock()
        request_digest = hashlib.sha256(
            (request["clusterIdentity"] + "\0" + request["requestId"] + "\0" + run_id)
            .encode("utf-8")
        ).hexdigest()[:32]
        point: RecoveryPointManifest = read_manifest({
            "schemaVersion": "recovery-point/v1beta1",
            "recoveryPointId": "point-" + request_digest,
            "clusterIdentity": request["clusterIdentity"],
            "objectKind": "control-plane",
            "namespace": None,
            "objectName": request["objectName"],
            "objectId": request["objectId"],
            "policyId": request["policyId"],
            "requestId": request["requestId"],
            "runId": run_id,
            "targetId": request["targetId"],
            "parametersSha256": request["parametersSha256"],
            "engineVersion": request["engineVersion"],
            "formatVersion": request["formatVersion"],
            "dataAt": data_at_text,
            "completedAt": completed_at,
            "artifact": {
                "fileName": artifact_path.name,
                "size": payload["size"],
                "sha256": payload["sha256"],
                "encryption": "age",
                "recoveryKeyRef": self.recovery_key_ref,
            },
        })
        return point, artifact_path


def backup_facts():
    """Collect local facts only after the coordinator selected a control-plane request."""
    from ..transport import node_facts

    return node_facts(None, False, None, None)
