# SPDX-License-Identifier: MIT
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_execution import (
    ControlPlaneRestoreEngineResult,
)
from scripts.operations.protection.control_plane_restore_target import ControlPlaneTarget
from scripts.operations.protection.control_plane_restore_verification import (
    ControlPlaneRestoreAPIVerifier,
)


MANIFESTS = Path(__file__).resolve().parents[1] / "examples" / "recovery-point-manifests.json"
FAKE_KUBECTL = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
while args and args[0].startswith("--"):
    args.pop(0)
state_path = Path(os.environ["ATLAS_FAKE_KUBECTL_STATE"])
state = json.loads(state_path.read_text())
if args[:3] == ["config", "view", "--minify"]:
    print(json.dumps({"clusters": [{"cluster": {"server": os.environ["ATLAS_FAKE_API_SERVER"]}}]}))
elif args[:3] == ["get", "namespace", "kube-system"]:
    print(json.dumps({"metadata": {"uid": os.environ["ATLAS_FAKE_CLUSTER_UID"]}}))
elif args[:2] == ["create", "-f"]:
    value = json.load(sys.stdin)
    name = value["metadata"]["name"]
    if name in state:
        print("already exists", file=sys.stderr)
        raise SystemExit(1)
    state[name] = value
    state_path.write_text(json.dumps(state, sort_keys=True))
    print(json.dumps(value))
elif args[:2] == ["get", "configmap"]:
    name = args[2]
    if name not in state:
        print("not found", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(state[name]))
else:
    raise SystemExit(2)
'''


class ScriptSSH:
    def __init__(self, directory, *, api_server, cluster_uid):
        self.directory = Path(directory)
        self.state_path = self.directory / "objects.json"
        self.state_path.write_text("{}")
        executable = self.directory / "kubectl"
        executable.write_text(FAKE_KUBECTL)
        executable.chmod(0o700)
        self.environment = dict(os.environ)
        self.environment.update({
            "PATH": str(self.directory) + os.pathsep + os.environ["PATH"],
            "ATLAS_FAKE_KUBECTL_STATE": str(self.state_path),
            "ATLAS_FAKE_API_SERVER": api_server,
            "ATLAS_FAKE_CLUSTER_UID": cluster_uid,
        })
        self.scripts = []
        self.output = None

    def run_script(self, target, script, *, timeout):
        self.scripts.append((target, script, timeout))
        result = subprocess.run(
            ["bash", "-s"], input=script, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout, check=False,
            env=self.environment,
        )
        if result.returncode:
            raise OperationError("ops.error.target")
        self.output = result.stdout
        return result.stdout

    def objects(self):
        return json.loads(self.state_path.read_text())


class ControlPlaneRestoreAPIVerifierTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.point = json.loads(MANIFESTS.read_text(encoding="utf-8"))[1]
        self.point["clusterIdentity"] = "12345678-restore-cluster"
        self.point["requestId"] = "request-cp-restore-01"
        self.point["recoveryPointId"] = "point-cp-restore-01"
        self.target = ControlPlaneTarget(
            "cp-dr-isolated-01", "10.20.1.27", "ubuntu", 22,
            "SHA256:" + "A" * 43, "/private/id_ed25519", "10.20.1.31",
            "/var/lib/atlas-kubekit/control-plane-restore/cp-dr-isolated-01", True,
        )
        self.result = ControlPlaneRestoreEngineResult(
            self.target.restore_target_id, "https://10.20.1.31:6443",
        )

    def ssh(self, *, api_server="https://10.20.1.31:6443", cluster_uid=None):
        return ScriptSSH(
            self.temporary.name, api_server=api_server,
            cluster_uid=cluster_uid or self.point["clusterIdentity"],
        )

    def test_api_read_create_and_readback_produce_stable_k1v_evidence(self):
        ssh = self.ssh()
        checks = ControlPlaneRestoreAPIVerifier(ssh).verify(
            self.result, self.point, self.target,
        )
        self.assertEqual([item["checkId"] for item in checks],
                         ["target-api-readable", "target-api-write"])
        self.assertEqual([item["status"] for item in checks], ["passed", "passed"])
        self.assertNotEqual(checks[0]["evidenceId"], checks[1]["evidenceId"])
        objects = ssh.objects()
        self.assertEqual(len(objects), 1)
        stored = next(iter(objects.values()))
        self.assertIs(stored["immutable"], True)
        self.assertEqual(stored["data"]["clusterIdentity"], self.point["clusterIdentity"])
        self.assertEqual(stored["data"]["recoveryPointId"], self.point["recoveryPointId"])
        self.assertIn('run(["create", "-f", "-"', ssh.scripts[0][1].decode())
        self.assertNotIn('run(["apply"', ssh.scripts[0][1].decode())

    def test_exact_existing_proof_is_idempotent_but_modified_proof_is_never_overwritten(self):
        ssh = self.ssh()
        verifier = ControlPlaneRestoreAPIVerifier(ssh)
        first = verifier.verify(self.result, self.point, self.target)
        original = ssh.objects()
        self.assertEqual(verifier.verify(self.result, self.point, self.target), first)
        self.assertEqual(ssh.objects(), original)

        proof_name = next(iter(original))
        corrupted = json.loads(json.dumps(original))
        corrupted[proof_name]["data"]["restoreTargetId"] = "foreign-target"
        ssh.state_path.write_text(json.dumps(corrupted, sort_keys=True))
        with self.assertRaises(OperationError):
            verifier.verify(self.result, self.point, self.target)
        self.assertEqual(ssh.objects(), corrupted)

    def test_wrong_endpoint_wrong_cluster_uid_and_wrong_target_fail_without_proof(self):
        wrong_endpoint = self.ssh(api_server="https://10.20.1.30:6443")
        with self.assertRaises(OperationError):
            ControlPlaneRestoreAPIVerifier(wrong_endpoint).verify(
                self.result, self.point, self.target,
            )
        self.assertEqual(wrong_endpoint.objects(), {})

        wrong_identity = self.ssh(cluster_uid="different-cluster-identity")
        with self.assertRaises(OperationError):
            ControlPlaneRestoreAPIVerifier(wrong_identity).verify(
                self.result, self.point, self.target,
            )
        self.assertEqual(wrong_identity.objects(), {})

        wrong_target = ControlPlaneRestoreEngineResult(
            "some-other-target", "https://10.20.1.31:6443",
        )
        with self.assertRaises(OperationError):
            ControlPlaneRestoreAPIVerifier(self.ssh()).verify(
                wrong_target, self.point, self.target,
            )

    def test_untrusted_or_non_https_endpoint_is_rejected_before_ssh(self):
        ssh = self.ssh()
        verifier = ControlPlaneRestoreAPIVerifier(ssh)
        for endpoint in (
            "http://10.20.1.31:6443", "https://10.20.1.30:6443",
            "https://10.20.1.31:6443/path", "https://user@10.20.1.31:6443",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(OperationError):
                verifier.verify(
                    ControlPlaneRestoreEngineResult(self.target.restore_target_id, endpoint),
                    self.point, self.target,
                )
        self.assertEqual(ssh.scripts, [])


if __name__ == "__main__":
    unittest.main()
