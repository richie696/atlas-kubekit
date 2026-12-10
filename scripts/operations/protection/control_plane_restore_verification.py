# SPDX-License-Identifier: MIT
"""Verify restored cluster identity and a durable API write on the target VIP."""
import base64
import hashlib
import json
import re
from urllib.parse import urlsplit

from ..models import OperationError
from ..adapters.pinned_ssh import PinnedSSH
from .control_plane_restore_execution import ControlPlaneRestoreEngineResult
from .identity import public_id
from .recovery_point import read_manifest


_REMOTE_VERIFY = r'''import base64, json, subprocess, sys
cfg = json.loads(base64.b64decode("@CONFIGURATION@"))

def run(args, payload=None):
    try:
        result = subprocess.run(
            ["kubectl", "--kubeconfig=/etc/kubernetes/admin.conf",
             "--request-timeout=10s", *args],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise SystemExit(10)
    return result

def get_json(args):
    result = run([*args, "-o", "json"])
    if result.returncode != 0 or len(result.stdout) > 1024 * 1024:
        raise SystemExit(11)
    try:
        return json.loads(result.stdout)
    except (UnicodeError, ValueError):
        raise SystemExit(12)

view = get_json(["config", "view", "--minify", "--raw"])
clusters = view.get("clusters")
if not isinstance(clusters, list) or len(clusters) != 1:
    raise SystemExit(13)
server = clusters[0].get("cluster", {}).get("server")
if server != cfg["apiServer"]:
    raise SystemExit(14)
namespace = get_json(["get", "namespace", "kube-system"])
metadata = namespace.get("metadata", {})
if metadata.get("uid") != cfg["clusterIdentity"]:
    raise SystemExit(15)

name = cfg["proofName"]
proof = {
    "apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
    "metadata": {
        "name": name, "namespace": "kube-system",
        "labels": cfg["labels"],
    },
    "data": cfg["proofData"],
}
created = run(["create", "-f", "-", "-o", "json"],
              json.dumps(proof, sort_keys=True, separators=(",", ":")).encode())
if created.returncode == 0:
    if len(created.stdout) > 1024 * 1024:
        raise SystemExit(16)
else:
    # Create is deliberately used instead of apply/replace. A retry may only
    # accept the exact immutable object created for this recovery request.
    existing = get_json(["get", "configmap", name, "-n", "kube-system"])
    existing_meta = existing.get("metadata", {})
    if (existing_meta.get("namespace") != "kube-system"
            or existing_meta.get("name") != name
            or existing_meta.get("labels") != cfg["labels"]
            or existing.get("immutable") is not True
            or existing.get("data") != cfg["proofData"]):
        raise SystemExit(17)

readback = get_json(["get", "configmap", name, "-n", "kube-system"])
readback_meta = readback.get("metadata", {})
if (readback_meta.get("namespace") != "kube-system"
        or readback_meta.get("name") != name
        or readback_meta.get("labels") != cfg["labels"]
        or readback.get("immutable") is not True
        or readback.get("data") != cfg["proofData"]):
    raise SystemExit(18)
print(json.dumps({
    "schemaVersion": "control-plane-api-verification/v1beta1",
    "apiServer": server,
    "clusterIdentity": metadata["uid"],
    "proofName": name,
    "created": created.returncode == 0,
}, sort_keys=True, separators=(",", ":")))
'''


def _api_server(value, target):
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except (AttributeError, TypeError, ValueError):
        raise OperationError("ops.error.target") from None
    if (parsed.scheme != "https" or not isinstance(parsed.hostname, str)
            or parsed.hostname.casefold() != target.api_vip.casefold()
            or port is None or not 1 <= port <= 65535
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise OperationError("ops.error.target")
    return "https://{}:{}".format(target.api_vip, port)


class ControlPlaneRestoreAPIVerifier:
    """Produce K1-V evidence only after target-bound API read, create and readback."""

    def __init__(self, ssh=None):
        self.ssh = ssh or PinnedSSH()

    def verify(self, result, manifest, target):
        point = read_manifest(manifest)
        if (not isinstance(result, ControlPlaneRestoreEngineResult)
                or result.restore_target_id != target.restore_target_id
                or getattr(target, "isolated", False) is not True):
            raise OperationError("ops.error.target")
        api_server = _api_server(result.api_endpoint, target)
        identity = point["clusterIdentity"]
        recovery_point_id = point["recoveryPointId"]
        request_id = point["requestId"]
        for value in (identity, recovery_point_id, request_id, target.restore_target_id):
            public_id(value)
        digest = hashlib.sha256("\0".join((
            identity, recovery_point_id, request_id, target.restore_target_id,
        )).encode("utf-8")).hexdigest()
        proof_name = "atlas-restore-proof-" + digest[:32]
        data = {
            "clusterIdentity": identity,
            "recoveryPointId": recovery_point_id,
            "restoreRequestId": request_id,
            "restoreTargetId": target.restore_target_id,
        }
        labels = {
            "app.kubernetes.io/managed-by": "atlas-kubekit",
            "atlas-kubekit.io/restore-proof": "v1",
            "atlas-kubekit.io/restore-request-hash": digest[:24],
        }
        configuration = {
            "apiServer": api_server, "clusterIdentity": identity,
            "proofName": proof_name, "proofData": data, "labels": labels,
        }
        encoded = base64.b64encode(json.dumps(
            configuration, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).decode("ascii")
        script = ("set -euo pipefail\npython3 - <<'ATLAS_CP_VERIFY_PY'\n"
                  + _REMOTE_VERIFY.replace("@CONFIGURATION@", encoded)
                  + "\nATLAS_CP_VERIFY_PY\n").encode("utf-8")
        try:
            raw = self.ssh.run_script(target, script, timeout=60)
            observed = json.loads(raw.decode("utf-8"))
        except OperationError:
            raise
        except (AttributeError, UnicodeError, ValueError, TypeError):
            raise OperationError("ops.error.target") from None
        if (not isinstance(observed, dict)
                or observed.keys() != {"schemaVersion", "apiServer", "clusterIdentity",
                                       "proofName", "created"}
                or observed["schemaVersion"] != "control-plane-api-verification/v1beta1"
                or observed["apiServer"] != api_server
                or observed["clusterIdentity"] != identity
                or observed["proofName"] != proof_name
                or type(observed["created"]) is not bool):
            raise OperationError("ops.error.target")
        evidence = "cp-api-" + digest[:32]
        return [
            {"checkId": "target-api-readable", "status": "passed",
             "evidenceId": evidence + "-read"},
            {"checkId": "target-api-write", "status": "passed",
             "evidenceId": evidence + "-write"},
        ]
