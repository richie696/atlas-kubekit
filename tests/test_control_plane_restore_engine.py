# SPDX-License-Identifier: MIT
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_engine import (
    SSHControlPlaneRestoreEngine, _REMOTE, _REMOTE_FINALIZE, _remote_script,
)
from scripts.operations.protection.control_plane_restore_execution import ControlPlaneRestoreEngineResult
from scripts.operations.protection.control_plane_restore_plan import build_control_plane_restore_plan
from scripts.operations.protection.control_plane_restore_target import ControlPlaneTarget
from scripts.operations.protection.control_plane_backup import FORMAT_VERSION


MANIFESTS = Path(__file__).resolve().parents[1] / "examples" / "recovery-point-manifests.json"
CA_PATHS = (
    "etc/kubernetes/pki/ca.crt", "etc/kubernetes/pki/ca.key",
    "etc/kubernetes/pki/front-proxy-ca.crt", "etc/kubernetes/pki/front-proxy-ca.key",
    "etc/kubernetes/pki/sa.key", "etc/kubernetes/pki/sa.pub",
    "etc/kubernetes/pki/etcd/ca.crt", "etc/kubernetes/pki/etcd/ca.key",
)


class SourceGate:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def verify(self, manifest):
        self.calls.append(manifest["clusterIdentity"])
        if self.error:
            raise self.error
        return SimpleNamespace(cluster_identity=manifest["clusterIdentity"],
                               api_vip="10.20.1.30",
                               host_key_fingerprint="SHA256:" + "B" * 43)


class TargetProbe:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def inspect_target(self, target, **kwargs):
        self.calls.append((target, kwargs))
        if self.error:
            raise self.error
        return SimpleNamespace(checks=("source-fenced", "target-empty"))


class Stager:
    def __init__(self, calls):
        self.calls = calls

    def stage(self, artifact, target):
        self.calls.append("stage")
        return SimpleNamespace(path=target.data_directory + "/incoming/payload.tar",
                               sha256="c" * 64, size=1234)


class Materializer:
    def __init__(self, calls):
        self.calls = calls

    def materialize(self, staged, target, artifact, manifest):
        self.calls.append("materialize")
        return target.data_directory + "/incoming/materials"


class SSH:
    def __init__(self, calls, result=None, error=None):
        self.calls = calls
        self.result = result
        self.error = error

    def run_script(self, target, script, *, timeout):
        self.calls.append(("remote-script", script, timeout))
        if self.error:
            raise self.error
        return self.result


class ControlPlaneRestoreEngineTest(unittest.TestCase):
    def setUp(self):
        self.point = json.loads(MANIFESTS.read_text(encoding="utf-8"))[1]
        self.point["engineVersion"] = "etcd-3-6-5"
        self.point["formatVersion"] = FORMAT_VERSION
        self.target = ControlPlaneTarget(
            "cp-dr-isolated-01", "10.20.1.27", "ubuntu", 22,
            "SHA256:" + "A" * 43, "/protected/id_ed25519", "10.20.1.31",
            "/var/lib/atlas-kubekit/control-plane-restore/cp-dr-isolated-01", True,
        )
        files = [{"path": "var/lib/k8s-deploy/cluster.conf", "size": 10,
                  "sha256": "a" * 64}]
        files.extend({"path": path, "size": 10, "sha256": "b" * 64}
                     for path in CA_PATHS)
        files.append({"path": "snapshot.db", "size": 100, "sha256": "d" * 64})
        self.artifact = SimpleNamespace(
            archive_path=Path("/private/verified.tar"),
            archive_manifest={"runId": "backup-run-01", "scope": "control-plane",
                              "clusterIdentity": "cluster-lab-0001",
                              "kubernetesVersion": "v1.33.2", "etcdVersion": "3.6.5",
                              "etcdToolSource": {"version": "3.6.5",
                                  "image": "registry.k8s.io/etcd:3.6.5-0",
                                  "digest": "sha256:" + "e" * 64},
                              "files": files},
            source_topology=SimpleNamespace(
                nodes=("lb1", "lb2", "cp1", "w1"),
                node_addresses=(("lb1", "10.20.1.21"), ("lb2", "10.20.1.22"),
                                ("cp1", "10.20.1.23"), ("w1", "10.20.1.24")),
                api_vip="10.20.1.30", api_port=6443,
                pod_cidr="10.244.0.0/16", service_cidr="10.96.0.0/12",
                image_repository="registry.k8s.io"),
        )
        self.plan = build_control_plane_restore_plan(self.point, self.artifact, self.target)
        self.calls = []
        self.source = SourceGate()
        self.target_probe = TargetProbe()
        self.success_output = json.dumps({
            "schemaVersion": "control-plane-restore-engine/v1beta1",
            "targetId": self.target.restore_target_id,
            "apiEndpoint": "https://10.20.1.31:6443",
            "clusterIdentity": self.point["clusterIdentity"], "status": "ready",
        }).encode()
        self.ssh = SSH(self.calls, result=self.success_output)
        self.engine = SSHControlPlaneRestoreEngine(
            self.ssh, source_isolation_gate=self.source,
            target_preflight=self.target_probe, stager=Stager(self.calls),
            materializer=Materializer(self.calls),
        )

    def test_preflight_rechecks_registered_source_and_empty_target_without_writes(self):
        self.engine.preflight(self.point, self.artifact, self.target, self.plan)
        self.assertEqual(self.source.calls, ["cluster-lab-0001"])
        self.assertEqual(len(self.target_probe.calls), 1)
        self.assertEqual(self.calls, [])

    def test_restore_rechecks_gates_stages_materializes_then_runs_one_fixed_engine(self):
        result = self.engine.restore(self.point, self.artifact, self.target, self.plan)
        self.assertEqual(result.restore_target_id, self.target.restore_target_id)
        self.assertEqual(result.api_endpoint, "https://10.20.1.31:6443")
        self.assertEqual(self.source.calls, ["cluster-lab-0001"])
        self.assertEqual(len(self.target_probe.calls), 1)
        self.assertEqual(self.calls[0:2], ["stage", "materialize"])
        remote = self.calls[2][1].decode("utf-8")
        encoded = remote.split('base64.b64decode("', 1)[1].split('"', 1)[0]
        config = json.loads(base64.b64decode(encoded))
        self.assertEqual(config["etcdRestoreArguments"][-3:],
                         ["--bump-revision", "1000000000", "--mark-compacted"])
        # kubeadm's YAML/JSON decoder needs a leading YAML marker and each
        # subsequent separator on its own line for multiple JSON-shaped documents.
        documents = config["kubeadmConfiguration"].splitlines(keepends=True)
        separators = [index for index, line in enumerate(documents) if line == "---\n"]
        self.assertEqual(len(separators), 2)
        self.assertEqual(separators[0], 0)
        self.assertEqual(
            [json.loads("".join(documents[start + 1:end]))
             for start, end in zip(separators, [separators[1], len(documents)])],
            [json.loads(document) for document in self.plan.kubeadm_documents],
        )
        self.assertLess(remote.index('"kubeadm-config-validation"'),
                        remote.index('phase("etcd-snapshot-restore", "running")'))
        self.assertIn("etcd-snapshot-restore", remote)
        self.assertIn('"prior-restore-attempt-present"', remote)
        self.assertLess(remote.index('"prior-restore-attempt-present"'),
                        remote.index('phase("target-preflight", "complete")'))
        self.assertIn('run(["kubeadm", "init", "phase", "certs", "all"', _REMOTE)
        self.assertNotIn("kubeadm reset", _REMOTE)

    def test_source_recheck_failure_prevents_target_transfer(self):
        self.engine.source_isolation_gate = SourceGate(
            OperationError("ops.protection.control_plane_source_isolation"))
        with self.assertRaises(OperationError):
            self.engine.restore(self.point, self.artifact, self.target, self.plan)
        self.assertEqual(self.calls, [])

    def test_physical_evidence_changed_after_staging_prevents_etcd_write(self):
        original_verify = self.source.verify

        def changing_proof(manifest):
            result = original_verify(manifest)
            result.evidence_id = "fence-first" if len(self.source.calls) == 1 else "fence-different"
            return result

        self.source.verify = changing_proof
        with self.assertRaises(OperationError):
            self.engine.restore(self.point, self.artifact, self.target, self.plan)
        self.assertEqual(self.calls, ["stage", "materialize"])

    def test_ambiguous_remote_result_is_explicitly_unknown(self):
        self.engine.ssh = SSH(self.calls, error=OperationError("ops.error.target"))
        with self.assertRaises(OperationError) as caught:
            self.engine.restore(self.point, self.artifact, self.target, self.plan)
        self.assertEqual(caught.exception.key, "ops.protection.restore_result_unknown")

    def test_remote_payload_uses_only_registry_derived_fixed_paths_and_verified_records(self):
        script = _remote_script(self.point, self.artifact, self.target, self.plan,
                                "c" * 64, 1234,
                                self.target.data_directory + "/incoming/materials")
        encoded = script.decode().split('base64.b64decode("', 1)[1].split('"', 1)[0]
        config = json.loads(base64.b64decode(encoded))
        self.assertEqual(config["base"], self.target.data_directory)
        self.assertEqual(config["records"]["snapshot.db"]["sha256"], "d" * 64)
        self.assertIn("var/lib/k8s-deploy/cluster.conf", config["materialsMarker"]["files"])
        self.assertEqual(config["apiEndpoint"], "https://10.20.1.31:6443")
        self.assertNotIn("ssh", config)

    def test_finalize_removes_only_sensitive_stage_after_verified_api_result(self):
        self.ssh.result = json.dumps({
            "schemaVersion": "control-plane-restore-engine/v1beta1",
            "targetId": self.target.restore_target_id,
            "clusterIdentity": self.point["clusterIdentity"],
            "sensitiveStageRemoved": True,
        }).encode()
        result = ControlPlaneRestoreEngineResult(
            self.target.restore_target_id, "https://10.20.1.31:6443",
        )
        evidence = self.engine.finalize(result, self.point, self.target)
        script = self.calls[-1][1].decode()
        self.assertRegex(evidence, r"^cp-cleanup-[a-f0-9]{32}$")
        self.assertIn("shutil.rmtree(incoming)", script)
        self.assertIn('"sensitiveStageRemoved": True', _REMOTE_FINALIZE)
        self.assertNotIn("/etc/kubernetes", _REMOTE_FINALIZE)


if __name__ == "__main__":
    unittest.main()
