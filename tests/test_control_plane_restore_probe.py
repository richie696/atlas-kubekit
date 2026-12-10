# SPDX-License-Identifier: MIT
import json
from pathlib import Path
from unittest.mock import patch
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_probe import (
    ControlPlaneRestoreTargetProbe, _remote_probe_script,
    _api_vip_is_serving,
)
from scripts.operations.protection.control_plane_restore_target import ControlPlaneTarget


MANIFESTS = Path(__file__).resolve().parents[1] / "examples" / "recovery-point-manifests.json"


class SSH:
    def __init__(self, facts):
        self.facts = facts
        self.calls = []

    def run_script(self, target, script, *, timeout):
        self.calls.append((target, script, timeout))
        return json.dumps(self.facts).encode()


class ControlPlaneRestoreTargetProbeTest(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(MANIFESTS.read_text(encoding="utf-8"))[1]
        self.target = ControlPlaneTarget(
            "cp-dr-isolated-01", "10.20.1.27", "ubuntu", 22,
            "SHA256:" + "A" * 43, "/protected/id_ed25519", "10.20.1.31",
            "/var/lib/atlas-kubekit/control-plane-restore/cp-dr-isolated-01", True,
        )
        self.facts = {
            "schemaVersion": "control-plane-restore-target-facts/v2",
            "hostname": "atlas-monitoring-cp1", "addresses": ["10.20.1.27"],
            "osId": "ubuntu", "osVersion": "24.04", "architecture": "x86_64",
            "clusterStatePresent": False, "restoreDirectoryState": "absent",
            "kubeletState": "inactive", "kubeadmVersion": "v1.33.2",
            "containerdAvailable": True,
        }

    def probe(self, *, facts=None, api_serving=False, vip_resolver=None):
        return ControlPlaneRestoreTargetProbe(
            facts_provider=lambda _target: self.facts if facts is None else facts,
            api_probe=lambda _vip, _port: api_serving,
            vip_resolver=vip_resolver or (lambda _vip, _port: ("10.20.1.31",)),
        )

    def test_empty_supported_registered_host_and_unused_vip_return_read_only_report(self):
        report = self.probe().inspect(self.manifest, self.target)
        self.assertEqual(report.restore_target_id, "cp-dr-isolated-01")
        self.assertEqual(report.hostname, "atlas-monitoring-cp1")
        self.assertIn("no-existing-control-plane-state", report.checks)
        self.assertIn("api-vip-not-serving-kubernetes-api", report.checks)

    def test_existing_cluster_state_nonempty_data_or_running_kubelet_fails_closed(self):
        for key, value in (("clusterStatePresent", True),
                           ("restoreDirectoryState", "non-empty"),
                           ("kubeletState", "active")):
            facts = dict(self.facts, **{key: value})
            with self.subTest(key=key), self.assertRaises(OperationError):
                self.probe(facts=facts).inspect(self.manifest, self.target)

    def test_wrong_os_architecture_or_target_address_fails_closed(self):
        for key, value in (("osVersion", "22.04"), ("architecture", "aarch64"),
                           ("addresses", ["10.20.1.28"]),
                           ("containerdAvailable", False)):
            facts = dict(self.facts, **{key: value})
            with self.subTest(key=key), self.assertRaises(OperationError):
                self.probe(facts=facts).inspect(self.manifest, self.target)

    def test_kubeadm_must_be_present_and_match_source_version_when_supplied(self):
        with self.assertRaises(OperationError):
            self.probe(facts=dict(self.facts, kubeadmVersion=None)).inspect(
                self.manifest, self.target)
        with self.assertRaises(OperationError):
            self.probe().inspect_target(self.target, expected_kubernetes_version="v1.34.0")
        report = self.probe().inspect_target(
            self.target, expected_kubernetes_version="v1.33.2")
        self.assertEqual(report.kubeadm_version, "v1.33.2")

    def test_vip_serving_or_owned_by_target_fails_closed(self):
        with self.assertRaises(OperationError):
            self.probe(api_serving=True).inspect(self.manifest, self.target)
        facts = dict(self.facts, addresses=["10.20.1.27", "10.20.1.31"])
        with self.assertRaises(OperationError):
            self.probe(facts=facts).inspect(self.manifest, self.target)

    def test_source_address_overlap_in_target_interfaces_or_resolved_vip_fails_closed(self):
        topology = type("Topology", (), {
            "node_addresses": (("cp1", "10.20.1.23"), ("w1", "10.20.1.24")),
            "api_vip": "10.20.1.30",
        })()
        with self.assertRaises(OperationError) as caught:
            self.probe(facts=dict(self.facts, addresses=["10.20.1.27", "10.20.1.24"])).inspect_target(
                self.target, source_topology=topology,
                source_host_key_fingerprint="SHA256:" + "B" * 43)
        self.assertEqual(caught.exception.key, "ops.protection.control_plane_target_conflict")

        resolved_source_vip = ControlPlaneRestoreTargetProbe(
            facts_provider=lambda _target: self.facts,
            api_probe=lambda _vip, _port: False,
            vip_resolver=lambda _vip, _port: ("10.20.1.30",),
        )
        with self.assertRaises(OperationError) as caught:
            resolved_source_vip.inspect_target(
                self.target, source_topology=topology,
                source_host_key_fingerprint="SHA256:" + "B" * 43)
        self.assertEqual(caught.exception.key, "ops.protection.control_plane_target_conflict")

        source_hostname = ControlPlaneRestoreTargetProbe(
            facts_provider=lambda _target: dict(self.facts, hostname="cp1"),
            api_probe=lambda _vip, _port: False,
            vip_resolver=lambda _vip, _port: ("10.20.1.31",),
        )
        # A recovered node may keep its Kubernetes node name. The host pin
        # distinguishes a separate restore machine from the source machine.
        report = source_hostname.inspect_target(
            self.target, source_topology=topology,
            source_host_key_fingerprint="SHA256:" + "B" * 43,
        )
        self.assertEqual(report.hostname, "cp1")
        with self.assertRaises(OperationError) as caught:
            source_hostname.inspect_target(
                self.target, source_topology=topology,
                source_host_key_fingerprint=self.target.host_key_fingerprint,
            )
        self.assertEqual(caught.exception.key, "ops.protection.control_plane_target_conflict")

    def test_source_topology_requires_verified_source_host_key(self):
        topology = type("Topology", (), {
            "node_addresses": (("cp1", "10.20.1.23"),),
            "api_vip": "10.20.1.30",
        })()
        with self.assertRaises(OperationError) as caught:
            self.probe().inspect_target(self.target, source_topology=topology)
        self.assertEqual(caught.exception.key,
                         "ops.protection.control_plane_target_preflight")

    def test_report_exposes_observed_target_and_resolved_vip_addresses(self):
        probe = ControlPlaneRestoreTargetProbe(
            facts_provider=lambda _target: self.facts,
            api_probe=lambda _vip, _port: False,
            vip_resolver=lambda _vip, _port: ("10.20.1.31", "10.20.1.32"),
        )
        report = probe.inspect_target(self.target)
        self.assertEqual(report.target_addresses, ("10.20.1.27",))
        self.assertEqual(report.resolved_api_vip_addresses, ("10.20.1.31", "10.20.1.32"))
        self.assertEqual(report.api_port, 6443)

    def test_api_probe_uses_tls_response_not_tcp_frontend_and_source_port(self):
        observations = []

        class Response:
            status = 503
            def read(self, _limit):
                return b"no healthy backend"

        class HTTPSConnection:
            def __init__(self, host, port, *, context, timeout):
                observations.append((host, port, timeout, context.check_hostname))
            def request(self, method, path, *, headers):
                observations.append((method, path, headers["Accept"]))
            def getresponse(self):
                return Response()
            def close(self):
                observations.append(("closed",))

        with patch("scripts.operations.protection.control_plane_restore_probe.http.client.HTTPSConnection",
                   HTTPSConnection):
            self.assertTrue(_api_vip_is_serving("10.20.1.31", 7443, timeout=4))
        self.assertEqual(observations[0], ("10.20.1.31", 7443, 4, False))
        self.assertIn(("GET", "/readyz", "text/plain"), observations)

    def test_api_probe_only_treats_refusal_as_unused_and_unknown_tls_as_error(self):
        class Refused:
            def __init__(self, *_args, **_kwargs):
                pass
            def request(self, *_args, **_kwargs):
                raise ConnectionRefusedError()
            def close(self):
                pass

        with patch("scripts.operations.protection.control_plane_restore_probe.http.client.HTTPSConnection",
                   Refused):
            self.assertFalse(_api_vip_is_serving("10.20.1.31", 6443))

        class Unknown:
            def __init__(self, *_args, **_kwargs):
                pass
            def request(self, *_args, **_kwargs):
                raise TimeoutError()
            def close(self):
                pass

        with patch("scripts.operations.protection.control_plane_restore_probe.http.client.HTTPSConnection",
                   Unknown), self.assertRaises(OperationError):
            _api_vip_is_serving("10.20.1.31", 6443)

    def test_preflight_resolves_and_probes_source_api_port(self):
        observed = []
        probe = ControlPlaneRestoreTargetProbe(
            facts_provider=lambda _target: self.facts,
            api_probe=lambda _vip, port: observed.append(("probe", port)) or False,
            vip_resolver=lambda _vip, port: observed.append(("resolve", port))
            or ("10.20.1.31",),
        )
        report = probe.inspect_target(self.target, expected_api_port=7443)
        self.assertEqual(report.api_port, 7443)
        self.assertEqual(observed, [("resolve", 7443), ("probe", 7443)])

    def test_malformed_facts_and_non_control_plane_manifests_are_rejected(self):
        with self.assertRaises(OperationError):
            self.probe(facts={}).inspect(self.manifest, self.target)
        manifest = dict(self.manifest, objectKind="postgresql")
        with self.assertRaises(OperationError):
            self.probe().inspect(manifest, self.target)

    def test_remote_probe_uses_only_registry_fixed_directory_and_read_only_commands(self):
        ssh = SSH(self.facts)
        target_probe = ControlPlaneRestoreTargetProbe(ssh=ssh, api_probe=lambda _vip, _port: False)
        target_probe.inspect(self.manifest, self.target)
        registered_target, script, timeout = ssh.calls[0]
        self.assertIs(registered_target, self.target)
        self.assertIn(self.target.data_directory, script.decode())
        self.assertIn("ip', '-j', '-4', 'addr', 'show", script.decode())
        self.assertNotIn("mkdir ", script.decode())
        self.assertNotIn("kubeadm reset", script.decode())
        self.assertEqual(timeout, 30)
        script_text = _remote_probe_script(self.target.data_directory).decode()
        self.assertIn("empty", script_text)
        self.assertIn("path_chain = (restore_path, *restore_path.parents)", script_text)
        self.assertIn("restore_stat = restore_path.lstat()", script_text)
        self.assertIn("restore_stat.st_uid != 0 or restore_stat.st_mode & 0o077", script_text)
        self.assertIn("Path(path).exists() or Path(path).is_symlink()", script_text)
        self.assertIn("kubeadm', 'version', '-o', 'short", script_text)
        for residual_state in (
            "/etc/kubernetes/pki",
            "/etc/kubernetes/manifests/kube-apiserver.yaml",
            "/etc/kubernetes/manifests/kube-controller-manager.yaml",
            "/etc/kubernetes/manifests/kube-scheduler.yaml",
            "/etc/kubernetes/manifests/etcd.yaml",
            "/var/lib/etcd/member",
            "/var/lib/kubelet/pki/kubelet-client-current.pem",
        ):
            with self.subTest(path=residual_state):
                self.assertIn(residual_state, script_text)


if __name__ == "__main__":
    unittest.main()
