# SPDX-License-Identifier: MIT
import unittest
from unittest.mock import patch

from scripts.operations.adapters.kubernetes import Kubernetes
from scripts.operations.kube_labels import sha256_label
from scripts.operations.models import OperationError


class KubernetesAdapterTest(unittest.TestCase):
    def test_managed_secret_identity_reads_only_metadata_and_key_presence(self):
        client = Kubernetes("/tmp/kubeconfig")
        raw = "uid-1\t7\tmonitoring\tbackup-auth\tpresent"
        with patch.object(client, "call", return_value=raw) as call:
            result = client.managed_secret_identity("monitoring", "auth", "token")
        self.assertEqual({"uid": "uid-1", "resourceVersion": "7", "owner": "monitoring",
                          "component": "backup-auth", "present": True}, result)
        args = call.call_args.args[0]
        self.assertEqual(args[:5], ["get", "secret", "auth", "-n", "monitoring"])
        self.assertIn("go-template=", args[-1])
        self.assertNotIn("-o", args[:5])

    def test_podmonitor_is_a_supported_namespaced_monitoring_resource(self):
        client = Kubernetes("/tmp/kubeconfig")
        with patch.object(client, "call", return_value={"items": []}) as call:
            client.get("podmonitors.monitoring.coreos.com", namespace="monitoring")
        args = call.call_args.args[0]
        self.assertIn("podmonitors.monitoring.coreos.com", args)
        self.assertNotIn("--all-namespaces", args)
        self.assertIn("-n", args)
        self.assertIn("monitoring", args)

    def test_longhorn_backup_objects_are_allowlisted_and_strict_create_preserves_errors(self):
        client = Kubernetes("/tmp/kubeconfig")
        for kind in ("volumes.longhorn.io", "backuptargets.longhorn.io",
                     "snapshots.longhorn.io", "backups.longhorn.io"):
            with self.subTest(kind=kind), patch.object(client, "call", return_value={"items": []}) as call:
                client.get(kind, "item-a", "longhorn-system")
                args = call.call_args.args[0]
                self.assertEqual(args[:4], ["get", kind, "item-a", "-n"])
                self.assertNotIn("--all-namespaces", args)

        resource = {"apiVersion": "longhorn.io/v1beta2", "kind": "Backup",
                    "metadata": {"name": "backup-a", "namespace": "longhorn-system"}}
        with patch.object(client, "call", return_value={"kind": "Backup"}) as call:
            client.create_required(resource)
        self.assertNotIn("allow_failure", call.call_args.kwargs)
        self.assertEqual(call.call_args.args[0], ["create", "-f", "-", "-o", "json"])
        with patch.object(client, "call", side_effect=OperationError("ops.change.kubernetes")):
            with self.assertRaises(OperationError):
                client.create_required(resource)

    def test_longhorn_restore_create_allowlist_accepts_only_scoped_resource_shapes(self):
        client = Kubernetes("/tmp/kubeconfig")
        resources = (
            {"apiVersion": "longhorn.io/v1beta2", "kind": "Volume",
             "metadata": {"name": "atlas-restore-abc", "namespace": "longhorn-system"}},
            {"apiVersion": "v1", "kind": "PersistentVolume",
             "metadata": {"name": "atlas-restore-abc-pv"}},
            {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
             "metadata": {"name": "restored-copy", "namespace": "recovered"}},
        )
        for resource in resources:
            with self.subTest(kind=resource["kind"]), \
                    patch.object(client, "call", return_value={"kind": resource["kind"]}) as call:
                client.create_required(resource)
                call.assert_called_once_with(["create", "-f", "-", "-o", "json"], value=resource)

    def test_longhorn_restore_create_rejects_wrong_scope_api_version_and_arbitrary_kind(self):
        client = Kubernetes("/tmp/kubeconfig")
        valid_volume = {"apiVersion": "longhorn.io/v1beta2", "kind": "Volume",
                        "metadata": {"name": "atlas-restore-abc", "namespace": "longhorn-system"}}
        invalid = (
            dict(valid_volume, metadata={"name": "atlas-restore-abc", "namespace": "default"}),
            dict(valid_volume, apiVersion="longhorn.io/v1beta1"),
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "credential",
                                                                       "namespace": "recovered"}},
            {"apiVersion": "v1", "kind": "PersistentVolume",
             "metadata": {"name": "pv-a", "namespace": "recovered"}},
            {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
             "metadata": {"name": "pvc-a", "namespace": "*"}},
        )
        for resource in invalid:
            with self.subTest(resource=resource), patch.object(client, "call") as call:
                with self.assertRaises(OperationError):
                    client.create_required(resource)
                call.assert_not_called()

    def test_restore_probe_pod_adapter_accepts_only_pinned_nonprivileged_claim_probe(self):
        client = Kubernetes("/tmp/kubeconfig")
        pod = {"apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": "atlas-verify-" + "a" * 18 + "-a",
                         "namespace": "recovered", "labels": {
                             "atlas-kubekit.io/restore-verifier": "longhorn-pvc-v1",
                             "atlas-kubekit.io/restore-request-sha256": sha256_label("b" * 64)}},
            "spec": {"automountServiceAccountToken": False, "restartPolicy": "Never",
                "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                     "runAsGroup": 10001,
                                     "seccompProfile": {"type": "RuntimeDefault"}},
                "containers": [{"name": "verify",
                    "image": "registry.example/probe@sha256:" + "c" * 64,
                    "command": ["sh", "-ec", "sleep 3600"],
                    "securityContext": {"allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
                    "volumeMounts": [{"name": "restored", "mountPath": "/data"}]}],
                "volumes": [{"name": "restored", "persistentVolumeClaim": {
                    "claimName": "restored-copy", "readOnly": False}}]}}
        with patch.object(client, "call", return_value={"kind": "Pod"}) as call:
            client.create_restore_probe_pod(pod)
        self.assertEqual(call.call_args.args[0], ["create", "-f", "-", "-o", "json"])
        unsafe = {**pod, "spec": {**pod["spec"], "automountServiceAccountToken": True}}
        with patch.object(client, "call") as call:
            with self.assertRaises(OperationError):
                client.create_restore_probe_pod(unsafe)
        call.assert_not_called()
        unsafe = {**pod, "spec": {**pod["spec"], "hostIPC": True}}
        with patch.object(client, "call") as call:
            with self.assertRaises(OperationError):
                client.create_restore_probe_pod(unsafe)
        call.assert_not_called()

    def test_restore_probe_exec_accepts_fixed_checks_and_rejects_path_traversal(self):
        client = Kubernetes("/tmp/kubeconfig")
        pod = "atlas-verify-" + "a" * 18 + "-a"
        safe = (
            ["sha256sum", "--", "/data/backup/known.txt"],
            ["sh", "-ec", "if test -L /data/.atlas-kubekit-restore-" + "b" * 24 +
             "; then printf SYMLINK; elif test -e /data/.atlas-kubekit-restore-" + "b" * 24 +
             "; then sha256sum -- /data/.atlas-kubekit-restore-" + "b" * 24 +
             "; else printf ABSENT; fi"],
            ["sh", "-ec", "set -C; umask 077; printf '%s' 'YQ==' | base64 -d > /data/.atlas-kubekit-restore-" +
             "b" * 24 + " && sync"],
        )
        with patch.object(client, "call", return_value="") as call:
            for command in safe:
                client.exec_restore_probe("recovered", pod, command)
        self.assertEqual(call.call_count, 3)
        with patch.object(client, "call") as call:
            with self.assertRaises(OperationError):
                client.exec_restore_probe("recovered", pod,
                    ["sha256sum", "--", "/data/../etc/passwd"])
        call.assert_not_called()

    def test_restore_probe_delete_uses_uid_and_resource_version_preconditions(self):
        client = Kubernetes("/tmp/kubeconfig")
        pod = "atlas-verify-" + "a" * 18 + "-a"
        digest = sha256_label("b" * 64)
        current = {"metadata": {"labels": {
            "atlas-kubekit.io/restore-verifier": "longhorn-pvc-v1",
            "atlas-kubekit.io/restore-request-sha256": digest}}}
        with patch.object(client, "get", return_value=current), \
                patch.object(client, "call", return_value={"kind": "Status"}) as call:
            client.delete_restore_probe_pod("recovered", pod, digest, "uid-123", "17")
        self.assertEqual(call.call_args_list[0].args[0], [
            "delete", "--raw=/api/v1/namespaces/recovered/pods/" + pod, "-f", "-"])
        self.assertEqual(call.call_args_list[0].kwargs["value"]["preconditions"], {
            "uid": "uid-123", "resourceVersion": "17"})
        self.assertEqual(call.call_args_list[1].args[0], [
            "wait", "--for=delete", "pod/" + pod, "-n", "recovered", "--timeout=60s"])
        with patch.object(client, "get", return_value=current), patch.object(client, "call") as call:
            with self.assertRaises(OperationError):
                client.delete_restore_probe_pod("recovered", pod, digest, "", "17")
        call.assert_not_called()

    def test_monitoring_resource_delete_uses_uid_and_resource_version_preconditions(self):
        client = Kubernetes("/tmp/kubeconfig")
        with patch.object(client, "call", return_value={"kind": "Status"}) as call:
            client.delete_monitoring_resource("prometheusrule", "monitoring", "atlas-test", "uid-123", "17")
        args = call.call_args.args[0]
        payload = call.call_args.kwargs["value"]
        self.assertIn("--raw=/apis/monitoring.coreos.com/v1/namespaces/monitoring/prometheusrules/atlas-test", args)
        self.assertEqual(payload["preconditions"], {"uid": "uid-123", "resourceVersion": "17"})

    def test_monitoring_resource_delete_rejects_unbounded_target(self):
        client = Kubernetes("/tmp/kubeconfig")
        for values in (("secret", "monitoring", "credentials", "uid", "1"),
                       ("networkpolicy", "*", "policy", "uid", "1")):
            with self.assertRaises(OperationError):
                client.delete_monitoring_resource(*values)

    def test_agent_cluster_refuses_to_publish_center_rules_and_routes(self):
        client = Kubernetes("/tmp/kubeconfig")
        for kind in ("PrometheusRule", "AlertmanagerConfig"):
            value = {"apiVersion": "monitoring.coreos.com/v1", "kind": kind,
                     "metadata": {"name": "atlas-test", "namespace": "monitoring"}}
            for operation in (client.create, client.replace):
                with self.subTest(kind=kind, operation=operation.__name__), \
                        patch.object(client, "get", return_value={"data": {"mode": "agent"}}), \
                        patch.object(client, "call") as call:
                    with self.assertRaises(OperationError) as raised:
                        operation(value)
                    self.assertEqual(raised.exception.key, "ops.monitoring.center_resources_require_center")
                    call.assert_not_called()

    def test_notification_secret_identity_query_returns_only_metadata(self):
        client = Kubernetes("/tmp/kubeconfig")
        raw = "atlas-old\tuid-1\t17\tmonitoring-notification-setup\troute\tatlas-email\n"
        with patch.object(client, "call", return_value=raw) as call:
            result = client.notification_secret_identities("monitoring")
        self.assertEqual(result, [{"name": "atlas-old", "uid": "uid-1", "resourceVersion": "17",
                                   "owner": "monitoring-notification-setup", "component": "route",
                                   "receiver": "atlas-email"}])
        args = call.call_args.args[0]
        self.assertEqual(args[:4], ["get", "secrets", "-n", "monitoring"])
        self.assertNotIn("-o", args[:4])
        self.assertIn("go-template=", args[-1])
        self.assertNotIn("secret-value", str(args))

    def test_notification_secret_identity_normalizes_missing_receiver_label(self):
        client = Kubernetes("/tmp/kubeconfig")
        raw = "atlas-old-relay\tuid-1\t17\tmonitoring-notification-setup\trelay-auth\t%!s(<nil>)\n"
        with patch.object(client, "call", return_value=raw):
            result = client.notification_secret_identities("monitoring")
        self.assertEqual(result[0]["receiver"], "")

    def test_notification_secret_delete_refetches_owner_and_uses_uid_resource_version_fences(self):
        client = Kubernetes("/tmp/kubeconfig")
        identity = {"name": "atlas-old", "uid": "uid-1", "resourceVersion": "17",
                    "owner": "monitoring-notification-setup", "component": "route",
                    "receiver": "atlas-email"}
        current = "atlas-old\tuid-1\t17\tmonitoring-notification-setup\troute\tatlas-email"
        with patch.object(client, "call", side_effect=(current, {"kind": "Status"})) as call:
            client.delete_notification_secret("monitoring", identity)
        args = call.call_args.args[0]
        payload = call.call_args.kwargs["value"]
        self.assertIn("--raw=/api/v1/namespaces/monitoring/secrets/atlas-old", args)
        self.assertEqual(payload["preconditions"], {"uid": "uid-1", "resourceVersion": "17"})

    def test_notification_secret_delete_rejects_stale_identity_and_unowned_secret(self):
        client = Kubernetes("/tmp/kubeconfig")
        identity = {"name": "atlas-old", "uid": "uid-1", "resourceVersion": "17",
                    "owner": "monitoring-notification-setup", "component": "route",
                    "receiver": "atlas-email"}
        with patch.object(client, "call", return_value="atlas-old\tuid-1\t18\tmonitoring-notification-setup\troute\tatlas-email") as call:
            with self.assertRaises(OperationError):
                client.delete_notification_secret("monitoring", identity)
        call.assert_called_once()
        identity["owner"] = "other"
        with patch.object(client, "call") as call:
            with self.assertRaises(OperationError):
                client.delete_notification_secret("monitoring", identity)
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
