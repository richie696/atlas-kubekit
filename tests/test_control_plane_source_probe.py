# SPDX-License-Identifier: MIT
from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_source_probe import (
    ControlPlaneSourceIsolationGate,
    ControlPlaneSourceIsolationProbe,
    _remote_probe_script,
)


MANIFESTS = Path(__file__).resolve().parents[1] / "examples" / "recovery-point-manifests.json"
CP_MANIFEST = json.loads(MANIFESTS.read_text(encoding="utf-8"))[1]


class Sources:
    def __init__(self, source):
        self.source = source
        self.calls = []

    def resolve(self, cluster_identity):
        self.calls.append(cluster_identity)
        if cluster_identity != self.source.cluster_identity:
            raise OperationError("ops.protection.reference_missing")
        return self.source


def source():
    return SimpleNamespace(
        source_target_id="source-cp-01", cluster_identity="cluster-lab-0001",
        host="10.20.1.23", ssh_user="ubuntu", ssh_port=22,
        host_key_fingerprint="SHA256:" + "A" * 43,
        ssh_identity_file="/private/key", api_vip="10.20.1.30",
        read_only_source=True,
    )


class ControlPlaneSourceIsolationProbeTests(unittest.TestCase):
    def test_requires_stopped_kubelet_local_api_and_every_vip_address_refused(self):
        checked = []
        probe = ControlPlaneSourceIsolationProbe(
            facts_provider=lambda _source: {
                "hostname": "cp1", "kubeletActive": False, "localApiServing": False,
            },
            vip_resolver=lambda _vip: ("10.20.1.30", "10.20.1.31"),
            api_probe=lambda address: checked.append(address) or True,
        )
        report = probe.inspect(CP_MANIFEST, source())
        self.assertEqual(checked, ["10.20.1.30", "10.20.1.31"])
        self.assertIn("source-kubelet-stopped", report.checks)
        self.assertIn("source-api-vip-refused", report.checks)

    def test_active_kubelet_or_local_api_blocks_restore(self):
        for facts in (
            {"hostname": "cp1", "kubeletActive": True, "localApiServing": False},
            {"hostname": "cp1", "kubeletActive": False, "localApiServing": True},
        ):
            with self.subTest(facts=facts):
                probe = ControlPlaneSourceIsolationProbe(
                    facts_provider=lambda _source, facts=facts: facts,
                    vip_resolver=lambda _vip: ("10.20.1.30",),
                    api_probe=lambda _address: True,
                )
                with self.assertRaises(OperationError):
                    probe.inspect(CP_MANIFEST, source())

    def test_reachable_or_unknown_source_vip_blocks_restore(self):
        for api_probe in (lambda _address: False,
                          lambda _address: (_ for _ in ()).throw(OperationError("ops.error.target"))):
            probe = ControlPlaneSourceIsolationProbe(
                facts_provider=lambda _source: {
                    "hostname": "cp1", "kubeletActive": False, "localApiServing": False,
                },
                vip_resolver=lambda _vip: ("10.20.1.30",), api_probe=api_probe,
            )
            with self.assertRaises(OperationError):
                probe.inspect(CP_MANIFEST, source())

    def test_manifest_source_identity_must_match_registration(self):
        probe = ControlPlaneSourceIsolationProbe(
            facts_provider=lambda _source: self.fail("must reject before SSH"),
        )
        manifest = dict(CP_MANIFEST, clusterIdentity="different-cluster")
        with self.assertRaises(OperationError):
            probe.inspect(manifest, source())

    def test_gate_resolves_registration_using_manifest_identity(self):
        registered = source()
        sources = Sources(registered)
        probe = ControlPlaneSourceIsolationProbe(
            facts_provider=lambda _source: {
                "hostname": "cp1", "kubeletActive": False, "localApiServing": False,
            },
            vip_resolver=lambda _vip: ("10.20.1.30",), api_probe=lambda _address: True,
        )
        report = ControlPlaneSourceIsolationGate(sources, probe).verify(CP_MANIFEST)
        self.assertEqual(sources.calls, ["cluster-lab-0001"])
        self.assertEqual(report.cluster_identity, "cluster-lab-0001")

    def test_remote_probe_is_fixed_read_only_script(self):
        script = _remote_probe_script("10.20.1.23")
        self.assertIn("systemctl','show','--property=LoadState,ActiveState','kubelet.service", script)
        self.assertIn("127.0.0.1", script)
        self.assertIn("10.20.1.23", script)
        for forbidden in ("systemctl stop", "kubeadm reset", "rm -rf", "etcdutl snapshot restore"):
            self.assertNotIn(forbidden, script)

    def test_remote_probe_only_trusts_explicit_inactive_state(self):
        with tempfile.TemporaryDirectory() as directory:
            systemctl = Path(directory) / "systemctl"
            systemctl.write_text(
                '#!/bin/sh\nprintf "LoadState=%s\\nActiveState=%s\\n" '
                '"$ATLAS_TEST_LOAD_STATE" "$ATLAS_TEST_KUBELET_STATE"\n', encoding="utf-8")
            systemctl.chmod(0o700)
            cases = [("loaded", state) for state in
                     ("inactive", "active", "activating", "deactivating", "failed", "")]
            cases.append(("not-found", "inactive"))
            for load, state in cases:
                with self.subTest(load=load, state=state):
                    env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                               ATLAS_TEST_LOAD_STATE=load, ATLAS_TEST_KUBELET_STATE=state)
                    reply = subprocess.run(["bash", "-c", _remote_probe_script("127.0.0.1")],
                                           env=env, capture_output=True, text=True, timeout=10)
                    if load == "loaded" and state in ("inactive", "active"):
                        self.assertEqual(reply.returncode, 0, reply.stderr)
                        self.assertIs(json.loads(reply.stdout)["kubeletActive"], state == "active")
                    else:
                        self.assertNotEqual(reply.returncode, 0)
                        self.assertFalse(reply.stdout)


if __name__ == "__main__":
    unittest.main()
