# SPDX-License-Identifier: MIT
"""Immutable, recovery-point-bound Longhorn content rules and PVC verifier."""
from contextlib import closing
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from ..kube_labels import sha256_label
from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import atomic_json, private_directory
from .identity import public_id


_SCHEMA = "longhorn-restore-verification/v1"
_OWNER_LABEL = "atlas-kubekit.io/restore-verifier"
_DIGEST_LABEL = "atlas-kubekit.io/restore-request-sha256"


def _validate_rules(target_id, recovery_point_id, rules):
    public_id(target_id)
    public_id(recovery_point_id)
    if (not isinstance(rules, dict) or set(rules) != {
            "schemaVersion", "restoreTargetId", "recoveryPointId", "probeImage",
            "knownFile", "expectedSha256"}
            or rules["schemaVersion"] != _SCHEMA
            or rules["restoreTargetId"] != target_id
            or rules["recoveryPointId"] != recovery_point_id):
        raise OperationError("ops.protection.reference_invalid")
    image = rules["probeImage"]
    path = rules["knownFile"]
    digest = rules["expectedSha256"]
    if (not isinstance(image, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,250}@sha256:[0-9a-f]{64}", image)
            or not isinstance(path, str)
            or len(path) > 200
            or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", path)
            or any(part in (".", "..") for part in path.split("/"))
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise OperationError("ops.protection.reference_invalid")
    return dict(rules)


class LonghornRestoreVerificationStore:
    """Owner-only immutable rules keyed by target and recovery point."""

    def __init__(self, directory):
        self.directory = private_directory(Path(directory).expanduser().absolute()
                                           / "longhorn-restore-verification")

    @staticmethod
    def _key(target_id, recovery_point_id):
        public_id(target_id)
        public_id(recovery_point_id)
        return target_id + "\0" + recovery_point_id

    def _path(self, target_id, recovery_point_id):
        return self.directory / (hashlib.sha256(
            self._key(target_id, recovery_point_id).encode()).hexdigest() + ".json")

    def save(self, target_id, recovery_point_id, rules):
        rules = _validate_rules(target_id, recovery_point_id, rules)
        path = self._path(target_id, recovery_point_id)
        lock = "lh-restore-verify-" + hashlib.sha256(
            self._key(target_id, recovery_point_id).encode()).hexdigest()[:40]
        with exclusive_lock(self.directory, lock):
            if path.exists() or path.is_symlink():
                if self.resolve(target_id, recovery_point_id) != rules:
                    raise OperationError("ops.protection.reference_conflict")
                return path
            atomic_json(path, rules)
        return path

    def resolve(self, target_id, recovery_point_id):
        path = self._path(target_id, recovery_point_id)
        if path.is_symlink():
            raise OperationError("ops.protection.private_file")
        descriptor = -1
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 65536):
                raise OperationError("ops.protection.private_file")
            with closing(os.fdopen(descriptor, "rb")) as stream:
                descriptor = -1
                rules = json.loads(stream.read(65537).decode("utf-8"))
        except FileNotFoundError:
            raise OperationError("ops.protection.reference_missing") from None
        except OperationError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError):
            raise OperationError("ops.protection.reference_invalid") from None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return _validate_rules(target_id, recovery_point_id, rules)

    @staticmethod
    def read_registration_file(path, target_id, recovery_point_id):
        if not isinstance(path, str) or not path:
            raise OperationError("ops.protection.reference_invalid")
        file = Path(path).expanduser().absolute()
        if any(parent.is_symlink() for parent in (file, *file.parents)):
            raise OperationError("ops.protection.private_file")
        descriptor = -1
        try:
            descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 65536):
                raise OperationError("ops.protection.private_file")
            with closing(os.fdopen(descriptor, "rb")) as stream:
                descriptor = -1
                rules = json.loads(stream.read(65537).decode("utf-8"))
        except OperationError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError):
            raise OperationError("ops.protection.reference_invalid") from None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return _validate_rules(target_id, recovery_point_id, rules)


class LonghornRestorePVCVerifier:
    """Read known content, write a unique probe, and prove it survives a remount."""

    def __init__(self, api, rules, *, timeout_seconds=300, sleep=time.sleep):
        self.api = api
        self.rules = rules
        self.timeout_seconds = timeout_seconds
        self.sleep = sleep

    def verify(self, result, manifest, request):
        rule_source = self.rules.resolve(request.restore_target_id, request.recovery_point_id) \
            if hasattr(self.rules, "resolve") else self.rules
        rule = _validate_rules(request.restore_target_id, request.recovery_point_id, rule_source)
        digest = hashlib.sha256(request.restore_request_id.encode()).hexdigest()
        base = "atlas-verify-" + digest[:18]
        labels = {_OWNER_LABEL: "longhorn-pvc-v1", _DIGEST_LABEL: sha256_label(digest)}
        probe_name = ".atlas-kubekit-restore-" + digest[:24]
        expected = rule["expectedSha256"]
        payload = ("atlas-kubekit-restore-probe:" + digest + "\n").encode()
        payload_sha = hashlib.sha256(payload).hexdigest()
        payload_b64 = base64.b64encode(payload).decode("ascii")
        checks = [{"checkId": "file-content-match", "status": "failed", "evidenceId": None},
                  {"checkId": "file-write", "status": "failed", "evidenceId": None}]
        try:
            first = base + "-a"
            self._ensure_pod(first, result, labels, rule["probeImage"])
            self._wait_ready(first, request.target_namespace)
            known = self.api.exec_restore_probe(
                request.target_namespace, first,
                ["sha256sum", "--", "/data/" + rule["knownFile"]])
            known_sha = _sha_from(known)
            checks[0]["status"] = "passed" if known_sha == expected else "failed"
            checks[0]["evidenceId"] = "sha256-" + (known_sha or "unknown")[:24]
            if checks[0]["status"] != "passed":
                return checks
            existing_probe = self.api.exec_restore_probe(request.target_namespace, first, [
                "sh", "-ec", "if test -L /data/" + probe_name +
                "; then printf SYMLINK; elif test -e /data/" + probe_name +
                "; then sha256sum -- /data/" + probe_name +
                "; else printf ABSENT; fi"])
            if "ABSENT" in existing_probe:
                self.api.exec_restore_probe(request.target_namespace, first, [
                    "sh", "-ec", "set -C; umask 077; printf '%s' '" + payload_b64 + "' | base64 -d > /data/" +
                    probe_name + " && sync"])
            elif _sha_from(existing_probe) != payload_sha:
                checks[1]["evidenceId"] = "sha256-" + (_sha_from(existing_probe) or "unknown")[:24]
                return checks
            self._delete_owned(first, request.target_namespace, digest, result,
                               rule["probeImage"])
            second = base + "-b"
            self._ensure_pod(second, result, labels, rule["probeImage"])
            self._wait_ready(second, request.target_namespace)
            readback = self.api.exec_restore_probe(
                request.target_namespace, second,
                ["sha256sum", "--", "/data/" + probe_name])
            write_sha = _sha_from(readback)
            checks[1]["status"] = "passed" if write_sha == payload_sha else "failed"
            checks[1]["evidenceId"] = "sha256-" + (write_sha or "unknown")[:24]
            self._delete_owned(second, request.target_namespace, digest, result,
                               rule["probeImage"])
            return checks
        except Exception:
            return checks
        finally:
            cleanup_failed = False
            for name in (base + "-a", base + "-b"):
                try:
                    self._delete_owned(name, request.target_namespace, digest, result,
                                       rule["probeImage"])
                except Exception:
                    cleanup_failed = True
            if cleanup_failed:
                checks[1]["status"] = "failed"

    def _ensure_pod(self, name, result, labels, image):
        pod = self.api.get("pod", name, result["targetNamespace"], optional=True)
        expected = self._pod_manifest(name, result, labels, image)
        if pod is not None:
            if not self._matches_pod(pod, expected):
                raise OperationError("ops.protection.longhorn_restore_integrity")
            return

        self.api.create_restore_probe_pod(expected)

    @staticmethod
    def _matches_pod(pod, expected):
        metadata, spec = pod.get("metadata", {}), pod.get("spec", {})
        expected_metadata, expected_spec = expected["metadata"], expected["spec"]
        containers, volumes = spec.get("containers", []), spec.get("volumes", [])
        expected_container = expected_spec["containers"][0]
        container = containers[0] if len(containers) == 1 else {}
        volume = volumes[0] if len(volumes) == 1 else {}
        claim = volume.get("persistentVolumeClaim", {})
        if not isinstance(claim, dict):
            return False
        # The API omits the default false value for a writable claim mount.
        volume = dict(volume, persistentVolumeClaim={"readOnly": False, **claim})
        scheduled = any(condition.get("type") == "PodScheduled" and condition.get("status") == "True"
                        for condition in pod.get("status", {}).get("conditions", []))
        # The verifier mounts restored data, which may contain application
        # secrets. Reject mutable hooks, injected environment and alternate
        # execution/device paths even when the expected command/image still
        # match. A label match alone never establishes pod ownership.
        forbidden_spec_fields = {
            "runtimeClassName", "hostAliases", "dnsConfig",
        }
        forbidden_container_fields = {
            "args", "workingDir", "ports", "env", "envFrom", "lifecycle",
            "volumeDevices", "livenessProbe", "readinessProbe", "startupProbe",
        }
        checks = (
            not any(field in spec for field in forbidden_spec_fields),
            "nodeName" not in spec or scheduled,
            not any(field in container for field in forbidden_container_fields),
            spec.get("securityContext") == expected_spec["securityContext"],
            volume == expected_spec["volumes"][0],
            metadata.get("name") == expected_metadata["name"],
            metadata.get("namespace") == expected_metadata["namespace"],
            all(metadata.get("labels", {}).get(key) == value
                for key, value in expected_metadata["labels"].items()),
            spec.get("automountServiceAccountToken") is False,
            spec.get("restartPolicy") == "Never",
            spec.get("securityContext", {}).get("runAsNonRoot") is True,
            spec.get("securityContext", {}).get("runAsUser") == 10001,
            spec.get("securityContext", {}).get("runAsGroup") == 10001,
            spec.get("securityContext", {}).get("seccompProfile", {}).get("type")
                == "RuntimeDefault",
            not spec.get("hostNetwork") and not spec.get("hostPID"),
            not spec.get("hostIPC") and not spec.get("shareProcessNamespace")
                and "hostUsers" not in spec,
            not spec.get("initContainers") and not spec.get("ephemeralContainers"),
            len(containers) == 1,
            container.get("name") == expected_container["name"],
            container.get("image") == expected_container["image"],
            container.get("command") == expected_container["command"],
            container.get("securityContext") == expected_container["securityContext"],
            container.get("volumeMounts") == expected_container["volumeMounts"],
            container.get("resources") == expected_container["resources"],
            len(volumes) == 1,
            volume.get("name") == "restored",
            claim.get("claimName") == expected_spec["volumes"][0][
                "persistentVolumeClaim"]["claimName"],
            claim.get("readOnly", False) is False,
        )
        return all(checks)

    @staticmethod
    def _pod_manifest(name, result, labels, image):
        return {
            "apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": name, "namespace": result["targetNamespace"],
                         "labels": labels},
            "spec": {"automountServiceAccountToken": False, "restartPolicy": "Never",
                     "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                          "runAsGroup": 10001,
                                          "seccompProfile": {"type": "RuntimeDefault"}},
                     "containers": [{"name": "verify", "image": image,
                         "command": ["sh", "-ec", "sleep 3600"],
                         "securityContext": {"allowPrivilegeEscalation": False,
                                             "readOnlyRootFilesystem": True,
                                             "capabilities": {"drop": ["ALL"]}},
                         "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                                       "limits": {"cpu": "100m", "memory": "64Mi"}},
                         "volumeMounts": [{"name": "restored", "mountPath": "/data"}]}],
                     "volumes": [{"name": "restored", "persistentVolumeClaim": {
                         "claimName": result["targetPvcName"], "readOnly": False}}]},
        }

    def _wait_ready(self, name, namespace):
        import time as _time
        deadline = _time.monotonic() + self.timeout_seconds
        while _time.monotonic() < deadline:
            pod = self.api.get("pod", name, namespace)
            if any(item.get("type") == "Ready" and item.get("status") == "True"
                   for item in pod.get("status", {}).get("conditions", [])):
                return
            if pod.get("status", {}).get("phase") in ("Failed", "Unknown"):
                raise OperationError("ops.protection.longhorn_restore_integrity")
            self.sleep(2)
        raise OperationError("ops.protection.longhorn_restore_integrity")

    def _delete_owned(self, name, namespace, digest, result, image):
        pod = self.api.get("pod", name, namespace, optional=True)
        if pod is None:
            return
        labels = {_OWNER_LABEL: "longhorn-pvc-v1", _DIGEST_LABEL: sha256_label(digest)}
        expected = self._pod_manifest(name, result, labels, image)
        if not self._matches_pod(pod, expected):
            raise OperationError("ops.protection.longhorn_restore_integrity")
        metadata = pod.get("metadata", {})
        self.api.delete_restore_probe_pod(
            namespace, name, labels[_DIGEST_LABEL], metadata.get("uid"), metadata.get("resourceVersion"),
        )


def _sha_from(output):
    match = re.match(r"^([0-9a-f]{64})\s+", output if isinstance(output, str) else "")
    return match.group(1) if match else None
