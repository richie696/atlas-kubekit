# SPDX-License-Identifier: MIT
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.arguments import parser_for
from scripts.operations.commands import control_plane_source_preflight, protection_profile
from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_source_fence import (
    ControlPlaneSourceFenceStore, SignedPhysicalSourceIsolationProbe,
)
from scripts.operations.protection.control_plane_source_target import ControlPlaneSourceTargetStore


@unittest.skipUnless(shutil.which("ssh-keygen"), "OpenSSH is required")
class SignedPhysicalIsolationTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name).resolve()
        self.profiles = self.root / "profiles"
        self.key = self.root / "signer"
        self.signing_key(self.key)
        self.fingerprint = "SHA256:" + "A" * 43
        self.asset = "pve-asset-a123"
        self.cluster = "cluster-fence-0001"
        self.target_id = "disconnected-cp"
        source_private_key = self.root / "source-ssh"
        source_private_key.write_text("fixture identity reference", encoding="utf-8")
        source_private_key.chmod(0o600)
        source_store = ControlPlaneSourceTargetStore(self.profiles)
        source_store.save(
            self.target_id, self.cluster, host="127.0.0.5", ssh_user="ubuntu",
            ssh_port=22, host_key_fingerprint=self.fingerprint, ssh_identity_file=str(source_private_key),
            api_vip="127.0.0.6",
        )
        self.source = source_store.resolve(self.cluster)
        self.registration = parser_for("en").parse_args([
            "--protection-profile-save", "--profile-dir", str(self.profiles),
            "--profile-kind", "control-plane-source-fence", "--profile-target-id", self.target_id,
            "--profile-source-cluster-identity", self.cluster, "--profile-fence-asset-id", self.asset,
            "--profile-fence-signer-key-file", str(self.key) + ".pub",
        ])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(protection_profile.perform(self.registration, lambda key, *args: key), 0)
        self.evidence = self.root / "fence.json"
        self.now = datetime.now(timezone.utc)
        self.payload = {
            "schemaVersion": "control-plane-source-fence-evidence/v1",
            "clusterIdentity": self.cluster, "sourceTargetId": self.target_id,
            "sourceHost": self.source.host, "sourceHostKeyFingerprint": self.fingerprint,
            "sourceApiVIP": self.source.api_vip, "assetId": self.asset,
            "state": "physically-disconnected",
            "observedAt": self.utc(self.now - timedelta(seconds=5)),
            "expiresAt": self.utc(self.now + timedelta(minutes=10)),
        }

    @staticmethod
    def utc(value):
        return value.isoformat().replace("+00:00", "Z")

    @staticmethod
    def signing_key(path):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                       check=True, timeout=5)
        Path(str(path) + ".pub").chmod(0o600)

    def sign(self, payload=None, key=None, namespace="atlas-kubekit-control-plane-fence"):
        signature = Path(str(self.evidence) + ".sig")
        signature.unlink(missing_ok=True)
        with self.evidence.open("w", encoding="utf-8") as output:
            json.dump(self.payload if payload is None else payload, output)
        self.evidence.chmod(0o600)
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key or self.key),
                        "-n", namespace, str(self.evidence)], check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        signature.chmod(0o600)

    def probe(self, **kwargs):
        return SignedPhysicalSourceIsolationProbe(
            ControlPlaneSourceFenceStore(self.profiles), self.evidence, **kwargs)

    def test_formal_preflight_verifies_real_signature_without_source_ssh(self):
        self.sign()
        Path(self.source.ssh_identity_file).unlink()
        with self.assertRaises(OperationError):
            ControlPlaneSourceTargetStore(self.profiles).resolve(self.cluster)
        args = parser_for("en").parse_args([
            "--control-plane-source-isolation-preflight", "--profile-dir", str(self.profiles),
            "--control-plane-source-target-id", self.target_id,
            "--control-plane-source-cluster-identity", self.cluster,
            "--control-plane-source-fence-evidence", str(self.evidence),
        ])
        with patch("scripts.operations.protection.control_plane_source_fence.socket.create_connection",
                   side_effect=TimeoutError), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(control_plane_source_preflight.perform(
                args, lambda key, *items: key, probe_factory=lambda: self.fail("SSH path used")), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["assetId"], self.asset)
        self.assertEqual(report["scope"], "read-only-source-physical-isolation")
        self.assertFalse(report["restorePermitted"])
        self.assertRegex(report["evidenceId"], r"^fence-[a-f0-9]{64}$")

    def test_evidence_is_pinned_to_identity_asset_and_time_window(self):
        invalid_values = (
            {"assetId": "different-asset"}, {"clusterIdentity": "different-cluster"},
            {"sourceHost": "127.0.0.7"}, {"sourceApiVIP": "127.0.0.7"},
            {"sourceHostKeyFingerprint": "SHA256:" + "B" * 43},
            {"sourceTargetId": "other-cp"}, {"state": "unreachable"},
            {"observedAt": self.utc(self.now + timedelta(seconds=1))},
            {"observedAt": self.utc(self.now - timedelta(minutes=5)),
             "expiresAt": self.utc(self.now - timedelta(seconds=1))},
            {"expiresAt": self.utc(self.now + timedelta(minutes=31))},
        )
        for fields in invalid_values:
            with self.subTest(fields=fields):
                self.sign(dict(self.payload, **fields))
                with self.assertRaises(OperationError):
                    self.probe(clock=lambda: self.now,
                               port_listening=lambda *_: self.fail("invalid proof reached network checks")
                               ).inspect_registered_source(self.source)

    def test_modified_wrong_signer_and_wrong_namespace_are_rejected(self):
        other = self.root / "other"
        self.signing_key(other)
        self.sign()
        self.evidence.write_bytes(self.evidence.read_bytes() + b"\n")
        with self.assertRaises(OperationError):
            self.probe().inspect_registered_source(self.source)
        for kwargs in ({"key": other}, {"namespace": "different-namespace"}):
            self.sign(**kwargs)
            with self.assertRaises(OperationError):
                self.probe().inspect_registered_source(self.source)

    def test_rechecks_expiry_and_rejects_any_live_source_endpoint(self):
        self.sign()
        for endpoint in ((self.source.host, 22), (self.source.host, 6443), (self.source.api_vip, 6443)):
            with self.subTest(endpoint=endpoint), self.assertRaises(OperationError):
                self.probe(port_listening=lambda *actual: actual == endpoint).inspect_registered_source(self.source)
        clock = iter([self.now, self.now + timedelta(minutes=11)])
        with self.assertRaises(OperationError):
            self.probe(clock=lambda: next(clock), port_listening=lambda *_: False).inspect_registered_source(
                self.source)

    def test_missing_insecure_or_symlinked_evidence_is_rejected(self):
        with self.assertRaises(OperationError):
            self.probe()
        self.sign()
        self.evidence.chmod(0o644)
        with self.assertRaises(OperationError):
            self.probe()
        self.evidence.chmod(0o600)
        link = self.root / "evidence-link"
        link.symlink_to(self.evidence)
        with self.assertRaises(OperationError):
            SignedPhysicalSourceIsolationProbe(ControlPlaneSourceFenceStore(self.profiles), link)
