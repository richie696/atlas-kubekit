# SPDX-License-Identifier: MIT
from copy import deepcopy
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts.operations.kube_labels import sha256_label
from scripts.operations.models import OperationError
from scripts.operations.protection.longhorn_restore_verification import (
    LonghornRestorePVCVerifier, LonghornRestoreVerificationStore,
)


TARGET = "restore-cluster-b"
POINT = "rp-volume-01"
KNOWN = "a" * 64
RULES = {
    "schemaVersion": "longhorn-restore-verification/v1",
    "restoreTargetId": TARGET,
    "recoveryPointId": POINT,
    "probeImage": "registry.example/restore-probe@sha256:" + "b" * 64,
    "knownFile": "backup/known.txt",
    "expectedSha256": KNOWN,
}


class _Api:
    def __init__(self, known=KNOWN, write_sha=None):
        self.pods = {}
        self.known = known
        self.write_sha = write_sha or "0" * 64
        self.probe_exists = False
        self.calls = []

    def get(self, kind, name, namespace, optional=False):
        pod = self.pods.get((namespace, name))
        if pod is None and not optional:
            raise OperationError("ops.change.kubernetes")
        return pod

    def create_restore_probe_pod(self, value):
        key = (value["metadata"]["namespace"], value["metadata"]["name"])
        if key in self.pods:
            raise OperationError("ops.change.kubernetes")
        metadata = dict(value["metadata"], uid="uid-" + value["metadata"]["name"],
                        resourceVersion="1")
        spec = deepcopy(value["spec"])
        spec["nodeName"] = "w1"
        del spec["volumes"][0]["persistentVolumeClaim"]["readOnly"]
        self.pods[key] = {"metadata": metadata, "spec": spec, "status": {"conditions": [
            {"type": "PodScheduled", "status": "True"}, {"type": "Ready", "status": "True"},
        ]}}
        self.calls.append(("create", key[1]))

    def exec_restore_probe(self, namespace, pod, command):
        self.calls.append(("exec", pod, tuple(command)))
        if command[0] == "sha256sum":
            if command[2].endswith("/backup/known.txt"):
                return self.known + "  " + command[2] + "\n"
            return self.write_sha + "  " + command[2]
        if "else printf ABSENT" in command[2]:
            return (self.write_sha + "  /data/.atlas-kubekit-restore-test\n"
                    if self.probe_exists else "ABSENT")
        if "base64 -d" in command[2]:
            self.probe_exists = True
        return ""

    def delete_restore_probe_pod(self, namespace, pod, digest, uid, resource_version):
        self.calls.append(("delete", pod, uid, resource_version))
        self.pods.pop((namespace, pod), None)


class LonghornRestoreVerificationTest(unittest.TestCase):
    def test_store_is_immutable_private_and_keyed_by_target_and_recovery_point(self):
        with tempfile.TemporaryDirectory() as folder:
            store = LonghornRestoreVerificationStore(Path(folder).resolve())
            path = store.save(TARGET, POINT, RULES)
            self.assertEqual(store.resolve(TARGET, POINT), RULES)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            changed = dict(RULES, expectedSha256="c" * 64)
            with self.assertRaises(OperationError):
                store.save(TARGET, POINT, changed)
            with self.assertRaises(OperationError):
                store.resolve(TARGET, "rp-volume-02")

    def test_rules_reject_mutable_images_unsafe_paths_and_wrong_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            store = LonghornRestoreVerificationStore(Path(folder).resolve())
            for changes in ({"probeImage": "busybox:latest"},
                            {"knownFile": "../secret"},
                            {"recoveryPointId": "rp-other"}):
                path = Path(folder) / "rules.json"
                path.write_text(__import__("json").dumps(dict(RULES, **changes)))
                path.chmod(0o600)
                with self.assertRaises(OperationError):
                    store.read_registration_file(str(path), TARGET, POINT)

    def test_known_file_and_cross_pod_write_must_both_match(self):
        probe = hashlib.sha256(("atlas-kubekit-restore-probe:" +
                               hashlib.sha256(b"restore-try-01").hexdigest() + "\n").encode()).hexdigest()
        api = _Api(write_sha=probe)
        verifier = LonghornRestorePVCVerifier(api, RULES, sleep=lambda _: None)
        result = {"targetNamespace": "recovered", "targetPvcName": "database-copy"}
        request = SimpleNamespace(restore_target_id=TARGET, recovery_point_id=POINT,
                                  restore_request_id="restore-try-01",
                                  target_namespace="recovered")
        checks = verifier.verify(result, {}, request)
        self.assertEqual([c["status"] for c in checks], ["passed", "passed"])
        self.assertEqual(api.pods, {})
        self.assertEqual([call[0] for call in api.calls].count("create"), 2)
        self.assertEqual([call[0] for call in api.calls].count("delete"), 2)
        writes = [call[2][-1] for call in api.calls
                  if call[0] == "exec" and "base64 -d" in call[2][-1]]
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0].startswith("set -C; umask 077; "))

    def test_same_request_retry_reuses_only_matching_persisted_probe_file(self):
        probe = hashlib.sha256(("atlas-kubekit-restore-probe:" +
                               hashlib.sha256(b"restore-try-01").hexdigest() + "\n").encode()).hexdigest()
        api = _Api(write_sha=probe)
        api.probe_exists = True
        verifier = LonghornRestorePVCVerifier(api, RULES, sleep=lambda _: None)
        result = {"targetNamespace": "recovered", "targetPvcName": "database-copy"}
        request = SimpleNamespace(restore_target_id=TARGET, recovery_point_id=POINT,
                                  restore_request_id="restore-try-01",
                                  target_namespace="recovered")
        checks = verifier.verify(result, {}, request)
        self.assertEqual([check["status"] for check in checks], ["passed", "passed"])
        self.assertFalse(any(call[0] == "exec" and "base64 -d" in call[2][-1]
                             for call in api.calls))

    def test_unknown_or_mismatched_known_content_never_reports_success(self):
        api = _Api("0" * 64)
        verifier = LonghornRestorePVCVerifier(api, RULES, sleep=lambda _: None)
        result = {"targetNamespace": "recovered", "targetPvcName": "database-copy"}
        request = SimpleNamespace(restore_target_id=TARGET, recovery_point_id=POINT,
                                  restore_request_id="restore-try-01",
                                  target_namespace="recovered")
        checks = verifier.verify(result, {}, request)
        self.assertEqual([c["status"] for c in checks], ["failed", "failed"])
        self.assertEqual(api.pods, {})

    def test_foreign_deterministic_probe_pod_is_never_reused_or_deleted(self):
        api = _Api()
        name = "atlas-verify-" + hashlib.sha256(b"restore-try-01").hexdigest()[:18] + "-a"
        api.pods[("recovered", name)] = {"metadata": {"labels": {
            "atlas-kubekit.io/restore-verifier": "someone-else"}}, "status": {}}
        verifier = LonghornRestorePVCVerifier(api, RULES, sleep=lambda _: None)
        request = SimpleNamespace(restore_target_id=TARGET, recovery_point_id=POINT,
                                  restore_request_id="restore-try-01",
                                  target_namespace="recovered")
        checks = verifier.verify({"targetNamespace": "recovered",
                                  "targetPvcName": "database-copy"}, {}, request)
        self.assertEqual([c["status"] for c in checks], ["failed", "failed"])
        self.assertEqual(api.pods[("recovered", name)]["metadata"]["labels"][
            "atlas-kubekit.io/restore-verifier"], "someone-else")

    def test_same_owner_label_with_mutated_pod_spec_is_not_reused_or_deleted(self):
        api = _Api()
        request = SimpleNamespace(restore_target_id=TARGET, recovery_point_id=POINT,
                                  restore_request_id="restore-try-01",
                                  target_namespace="recovered")
        result = {"targetNamespace": "recovered", "targetPvcName": "database-copy"}
        verifier = LonghornRestorePVCVerifier(api, RULES, sleep=lambda _: None)
        digest = hashlib.sha256(request.restore_request_id.encode()).hexdigest()
        name = "atlas-verify-" + digest[:18] + "-a"
        labels = {"atlas-kubekit.io/restore-verifier": "longhorn-pvc-v1",
                  "atlas-kubekit.io/restore-request-sha256": sha256_label(digest)}
        pod = verifier._pod_manifest(name, result, labels, RULES["probeImage"])
        pod["spec"]["hostIPC"] = True
        api.pods[("recovered", name)] = {"metadata": pod["metadata"], "spec": pod["spec"],
                                          "status": {}}
        checks = verifier.verify(result, {}, request)
        self.assertEqual([check["status"] for check in checks], ["failed", "failed"])
        self.assertIn(("recovered", name), api.pods)

    def test_same_owner_pod_with_injected_execution_fields_is_not_reused_or_deleted(self):
        request = SimpleNamespace(restore_target_id=TARGET, recovery_point_id=POINT,
                                  restore_request_id="restore-try-01",
                                  target_namespace="recovered")
        result = {"targetNamespace": "recovered", "targetPvcName": "database-copy"}
        digest = hashlib.sha256(request.restore_request_id.encode()).hexdigest()
        name = "atlas-verify-" + digest[:18] + "-a"
        labels = {"atlas-kubekit.io/restore-verifier": "longhorn-pvc-v1",
                  "atlas-kubekit.io/restore-request-sha256": sha256_label(digest)}
        for field, value in (("envFrom", [{"secretRef": {"name": "app-secret"}}]),
                             ("lifecycle", {"postStart": {"exec": {"command": ["sh"]}}}),
                             ("volumeDevices", [{"devicePath": "/dev/data"}])):
            with self.subTest(field=field):
                api = _Api()
                pod = self._pod_with_field(name, result, labels, RULES["probeImage"], field, value)
                api.pods[("recovered", name)] = pod
                verifier = LonghornRestorePVCVerifier(api, RULES, sleep=lambda _: None)
                checks = verifier.verify(result, {}, request)
                self.assertEqual([check["status"] for check in checks], ["failed", "failed"])
                self.assertIn(("recovered", name), api.pods)
                self.assertFalse(any(call[0] == "delete" for call in api.calls))

    def test_same_owner_pod_with_security_or_mount_override_is_not_reused_or_deleted(self):
        request = SimpleNamespace(restore_target_id=TARGET, recovery_point_id=POINT,
                                  restore_request_id="restore-try-01",
                                  target_namespace="recovered")
        result = {"targetNamespace": "recovered", "targetPvcName": "database-copy"}
        digest = hashlib.sha256(request.restore_request_id.encode()).hexdigest()
        name = "atlas-verify-" + digest[:18] + "-a"
        labels = {"atlas-kubekit.io/restore-verifier": "longhorn-pvc-v1",
                  "atlas-kubekit.io/restore-request-sha256": sha256_label(digest)}
        mutations = (
            ("fsGroup", lambda spec: spec["securityContext"].update(fsGroup=0)),
            ("hostUsers", lambda spec: spec.update(hostUsers=False)),
            ("mountPropagation", lambda spec: spec["containers"][0]["volumeMounts"][0].update(
                mountPropagation="Bidirectional")),
        )
        for field, mutate in mutations:
            with self.subTest(field=field):
                api = _Api()
                pod = LonghornRestorePVCVerifier._pod_manifest(
                    name, result, labels, RULES["probeImage"],
                )
                mutate(pod["spec"])
                api.pods[("recovered", name)] = {
                    "metadata": dict(pod["metadata"], uid="foreign-uid", resourceVersion="3"),
                    "spec": pod["spec"],
                    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                }
                verifier = LonghornRestorePVCVerifier(api, RULES, sleep=lambda _: None)
                checks = verifier.verify(result, {}, request)
                self.assertEqual([check["status"] for check in checks], ["failed", "failed"])
                self.assertIn(("recovered", name), api.pods)
                self.assertFalse(any(call[0] == "delete" for call in api.calls))

    @staticmethod
    def _pod_with_field(name, result, labels, image, field, value):
        pod = LonghornRestorePVCVerifier._pod_manifest(name, result, labels, image)
        pod["spec"]["containers"][0][field] = value
        return {"metadata": dict(pod["metadata"], uid="foreign-uid", resourceVersion="3"),
                "spec": pod["spec"],
                "status": {"conditions": [{"type": "Ready", "status": "True"}]}}


if __name__ == "__main__":
    unittest.main()
