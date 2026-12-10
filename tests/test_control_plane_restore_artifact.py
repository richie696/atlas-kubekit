# SPDX-License-Identifier: MIT
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_artifact import (
    ControlPlaneRestoreArtifactVerifier, _RESTORE_REQUIRED_PATHS,
    _parse_restore_cluster_config,
)
from scripts.operations.protection.control_plane_backup import FORMAT_VERSION

OPENSSL_BIN = shutil.which("openssl")
VALID_CLUSTER_CONFIG = b"""NODES=(lb1 lb2 cp1 w1)
CLUSTER_NAME=atlas-lab
SSH_USER=ubuntu
PROFILE=standard
CLUSTER_PURPOSE=application
VIP=10.20.1.30
APP_INGRESS_VIP=''
LB_STATS_ALLOWED_CIDR=''
LOCAL_REGISTRY_HOST=''
K8S_IMAGE_REPOSITORY=registry.k8s.io
API_PORT=6443
VRRP_ID=51
POD_CIDR=10.244.0.0/16
SVC_CIDR=10.96.0.0/12
AUTH_PASS=fixture-secret
IP[lb1]=10.20.1.21
IP[lb2]=10.20.1.22
IP[cp1]=10.20.1.23
IP[w1]=10.20.1.24
"""


class Identities:
    def __init__(self, path):
        self.path = path
        self.references = []

    def resolve(self, reference):
        self.references.append(reference)
        return self.path


class DecryptedProcess:
    def __init__(self, payload):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, payload)
        os.close(write_fd)
        self.stdout = os.fdopen(read_fd, "rb")
        self.payload = payload

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass

    def poll(self):
        return 0


def _popen_with_age_payload(payload):
    real_popen = subprocess.Popen

    def start(args, *positional, **options):
        if args and args[0] == "/usr/bin/age":
            return DecryptedProcess(payload)
        return real_popen(args, *positional, **options)

    return start


class ControlPlaneRestoreArtifactTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.material_directory = tempfile.TemporaryDirectory(dir=Path.home())
        directory = Path(cls.material_directory.name)
        cls.materials = {}
        for name in ("ca", "front-proxy-ca", "etcd-ca"):
            key = directory / (name + ".key")
            certificate = directory / (name + ".crt")
            subprocess.run([
                shutil.which("openssl"), "req", "-x509", "-newkey", "rsa:2048",
                "-nodes", "-keyout", str(key), "-out", str(certificate),
                "-days", "2", "-subj", "/CN=" + name,
                "-addext", "basicConstraints=critical,CA:TRUE",
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            suffix = {"ca": "ca", "front-proxy-ca": "front-proxy-ca",
                      "etcd-ca": "etcd"}[name]
            if name == "etcd-ca":
                suffix += "/ca"
            cls.materials["etc/kubernetes/pki/" + suffix + ".crt"] = certificate.read_bytes()
            cls.materials["etc/kubernetes/pki/" + suffix + ".key"] = key.read_bytes()
        service_key = directory / "sa.key"
        service_public = directory / "sa.pub"
        subprocess.run([
            shutil.which("openssl"), "genpkey", "-algorithm", "RSA", "-out",
            str(service_key), "-pkeyopt", "rsa_keygen_bits:2048",
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run([
            shutil.which("openssl"), "pkey", "-in", str(service_key), "-pubout",
            "-out", str(service_public),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.materials["etc/kubernetes/pki/sa.key"] = service_key.read_bytes()
        cls.materials["etc/kubernetes/pki/sa.pub"] = service_public.read_bytes()
        wrong_key = directory / "wrong.key"
        subprocess.run([
            shutil.which("openssl"), "genpkey", "-algorithm", "RSA", "-out",
            str(wrong_key), "-pkeyopt", "rsa_keygen_bits:2048",
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.materials["test/wrong-key"] = wrong_key.read_bytes()
        wrong_public = directory / "wrong.pub"
        subprocess.run([
            shutil.which("openssl"), "pkey", "-in", str(wrong_key), "-pubout",
            "-out", str(wrong_public),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.materials["test/wrong-public"] = wrong_public.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.material_directory.cleanup()

    def _fixture(self, root, material_overrides=None):
        snapshot = b"safe-etcd-snapshot"
        restore_files = {
            path: (b"placeholder-private-material" if path.endswith(".key")
                   else b"placeholder-kubeadm-material")
            for path in sorted(_RESTORE_REQUIRED_PATHS)
        }
        restore_files["var/lib/k8s-deploy/cluster.conf"] = VALID_CLUSTER_CONFIG
        restore_files.update({key: value for key, value in self.materials.items()
                              if key in restore_files})
        restore_files.update(material_overrides or {})
        embedded = {
            "schemaVersion": 1,
            "runId": "run-cp",
            "toolVersion": "etcd-3-6-0",
            "kubernetesVersion": "v1.33.2",
            "createdAt": "2026-12-04T01:00:00Z",
            "sourceFingerprint": "a" * 64,
            "scope": "control-plane",
            "clusterIdentity": "cluster-lab-0001",
            "etcdVersion": "3.6.0",
            "coverage": {"configuration": True, "etcd": True,
                         "volumes": False, "applications": False},
            "files": ([{"path": "snapshot.db", "size": len(snapshot),
                        "sha256": hashlib.sha256(snapshot).hexdigest()}]
                      + [{"path": path, "size": len(payload),
                          "sha256": hashlib.sha256(payload).hexdigest()}
                         for path, payload in restore_files.items()]),
        }
        archive_path = root / "clear.tar"
        with tarfile.open(archive_path, "w") as archive:
            members = [("snapshot.db", snapshot)]
            members.extend(("payload/" + path, payload)
                           for path, payload in restore_files.items())
            members.append(("manifest.json", json.dumps(embedded).encode()))
            for name, payload in members:
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                with tempfile.TemporaryFile() as stream:
                    stream.write(payload)
                    stream.seek(0)
                    archive.addfile(info, stream)
        clear = archive_path.read_bytes()
        cipher = root / "payload.tar.age"
        cipher.write_bytes(b"age-encryption.org/v1\n" + b"ciphertext")
        cipher.chmod(0o600)
        identity = root / "identity.txt"
        identity.write_text("AGE-SECRET-KEY-1TEST\n")
        identity.chmod(0o600)
        point = json.loads((Path(__file__).resolve().parents[1] /
                            "examples/recovery-point-manifests.json").read_text())[1]
        point = copy.deepcopy(point)
        point.update(engineVersion="etcd-3-6-0",
                     formatVersion=FORMAT_VERSION)
        point["artifact"].update(fileName=cipher.name, size=cipher.stat().st_size,
                                 sha256=hashlib.sha256(cipher.read_bytes()).hexdigest(),
                                 recoveryKeyRef="age/lab@v1")
        return point, cipher, identity, clear

    def _fixture_without_restore_material(self, root):
        point, cipher, identity, _clear = self._fixture(root)
        # Rebuild a validly hashed backup containing the snapshot but omitting
        # one required signing root, modeling external-CA/incomplete backups.
        snapshot = b"safe-etcd-snapshot"
        restore_files = {
            path: (b"placeholder-private-material" if path.endswith(".key")
                   else b"placeholder-kubeadm-material")
            for path in sorted(_RESTORE_REQUIRED_PATHS)
            if path != "etc/kubernetes/pki/ca.key"
        }
        restore_files["var/lib/k8s-deploy/cluster.conf"] = VALID_CLUSTER_CONFIG
        restore_files.update({key: value for key, value in self.materials.items()
                              if key in restore_files})
        embedded = {
            "schemaVersion": 1, "runId": point["runId"],
            "toolVersion": point["engineVersion"],
            "kubernetesVersion": "v1.33.2",
            "createdAt": "2026-12-04T01:00:00Z",
            "sourceFingerprint": "a" * 64, "scope": "control-plane",
            "clusterIdentity": point["clusterIdentity"], "etcdVersion": "3.6.0",
            "coverage": {"configuration": True, "etcd": True,
                          "volumes": False, "applications": False},
            "files": ([{"path": "snapshot.db", "size": len(snapshot),
                        "sha256": hashlib.sha256(snapshot).hexdigest()}]
                      + [{"path": path, "size": len(payload),
                          "sha256": hashlib.sha256(payload).hexdigest()}
                         for path, payload in restore_files.items()]),
        }
        archive_path = root / "incomplete.tar"
        with tarfile.open(archive_path, "w") as archive:
            members = [("snapshot.db", snapshot)]
            members.extend(("payload/" + path, payload)
                           for path, payload in restore_files.items())
            members.append(("manifest.json", json.dumps(embedded).encode()))
            for name, payload in members:
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                with tempfile.TemporaryFile() as stream:
                    stream.write(payload)
                    stream.seek(0)
                    archive.addfile(info, stream)
        return point, cipher, identity, archive_path.read_bytes()

    def test_decrypts_and_checks_point_identity_and_etcd_version_before_yield(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            root = Path(temporary)
            point, cipher, identity, clear = self._fixture(root)
            identities = Identities(identity)
            verifier = ControlPlaneRestoreArtifactVerifier(identities, root / "tmp")
            with patch("scripts.operations.protection.control_plane_restore_artifact.shutil.which",
                       side_effect=lambda name: "/usr/bin/age" if name == "age" else OPENSSL_BIN), patch(
                "scripts.operations.protection.control_plane_restore_artifact.subprocess.Popen",
                side_effect=_popen_with_age_payload(clear),
            ):
                with verifier.open(point, cipher) as verified:
                    self.assertEqual(verified.archive_manifest["runId"], point["runId"])
                    self.assertTrue(verified.archive_path.is_file())
                    self.assertEqual(verified.archive_path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(verified.source_topology.api_vip, "10.20.1.30")
                    self.assertEqual(verified.source_topology.node_addresses[2],
                                     ("cp1", "10.20.1.23"))
            self.assertFalse(verified.archive_path.exists())
            self.assertEqual(identities.references, ["age/lab@v1"])

    def test_wrong_point_identity_is_rejected_and_plaintext_cleaned(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            root = Path(temporary)
            point, cipher, identity, clear = self._fixture(root)
            point["runId"] = "different-run"
            verifier = ControlPlaneRestoreArtifactVerifier(Identities(identity), root / "tmp")
            with patch("scripts.operations.protection.control_plane_restore_artifact.shutil.which",
                       side_effect=lambda name: "/usr/bin/age" if name == "age" else OPENSSL_BIN), patch(
                "scripts.operations.protection.control_plane_restore_artifact.subprocess.Popen",
                side_effect=_popen_with_age_payload(clear),
            ):
                with self.assertRaises(OperationError):
                    with verifier.open(point, cipher):
                        self.fail("mismatched archive must not be yielded")
            self.assertEqual(list((root / "tmp").iterdir()), [])

    def test_missing_kubeadm_ca_material_is_rejected_before_yield(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            root = Path(temporary)
            point, cipher, identity, incomplete = self._fixture_without_restore_material(root)
            verifier = ControlPlaneRestoreArtifactVerifier(Identities(identity), root / "tmp")
            with patch("scripts.operations.protection.control_plane_restore_artifact.shutil.which",
                       side_effect=lambda name: "/usr/bin/age" if name == "age" else OPENSSL_BIN), patch(
                "scripts.operations.protection.control_plane_restore_artifact.subprocess.Popen",
                side_effect=_popen_with_age_payload(incomplete),
            ):
                with self.assertRaises(OperationError) as error:
                    with verifier.open(point, cipher):
                        self.fail("incomplete kubeadm materials must not be yielded")
            self.assertEqual(error.exception.key, "ops.protection.integrity")
            self.assertEqual(list((root / "tmp").iterdir()), [])

    def test_mismatched_ca_private_key_is_rejected_before_yield(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            root = Path(temporary)
            point, cipher, identity, clear = self._fixture(root, {
                "etc/kubernetes/pki/ca.key": self.materials["test/wrong-key"],
            })
            verifier = ControlPlaneRestoreArtifactVerifier(Identities(identity), root / "tmp")
            with patch("scripts.operations.protection.control_plane_restore_artifact.shutil.which",
                       side_effect=lambda name: "/usr/bin/age" if name == "age" else OPENSSL_BIN), patch(
                "scripts.operations.protection.control_plane_restore_artifact.subprocess.Popen",
                side_effect=_popen_with_age_payload(clear),
            ):
                with self.assertRaises(OperationError) as error:
                    with verifier.open(point, cipher):
                        self.fail("mismatched signing key must not be yielded")
            self.assertEqual(error.exception.key, "ops.protection.integrity")
            self.assertEqual(list((root / "tmp").iterdir()), [])

    def test_restore_config_accepts_supported_single_control_plane_topology(self):
        topology = _parse_restore_cluster_config(VALID_CLUSTER_CONFIG)
        self.assertEqual(topology.api_vip, "10.20.1.30")
        self.assertEqual(dict(topology.node_addresses)["cp1"], "10.20.1.23")
        self.assertEqual(topology.pod_cidr, "10.244.0.0/16")

    def test_restore_config_rejects_multi_control_plane_topology(self):
        config = VALID_CLUSTER_CONFIG.replace(b"NODES=(lb1 lb2 cp1 w1)",
                                              b"NODES=(lb1 lb2 cp1 cp2 w1)")
        config += b"IP[cp2]=10.20.1.25\n"
        with self.assertRaises(OperationError) as error:
            _parse_restore_cluster_config(config)
        self.assertEqual(error.exception.key, "ops.protection.integrity")

    def test_restore_config_rejects_shell_syntax_without_executing_it(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            marker = Path(temporary) / "executed"
            payload = VALID_CLUSTER_CONFIG.replace(
                b"PROFILE=standard",
                ("PROFILE=$(touch " + str(marker) + ")").encode(),
            )
            with self.assertRaises(OperationError):
                _parse_restore_cluster_config(payload)
            self.assertFalse(marker.exists())

    def test_restore_config_rejects_overlapping_networks_and_duplicate_fields(self):
        overlap = VALID_CLUSTER_CONFIG.replace(b"10.96.0.0/12", b"10.244.0.0/16")
        duplicate = VALID_CLUSTER_CONFIG + b"VIP=10.20.1.31\n"
        for payload in (overlap, duplicate):
            with self.subTest(payload=payload[-32:]):
                with self.assertRaises(OperationError) as error:
                    _parse_restore_cluster_config(payload)
                self.assertEqual(error.exception.key, "ops.protection.integrity")

    def test_mismatched_service_account_public_key_is_rejected_before_yield(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            root = Path(temporary)
            point, cipher, identity, clear = self._fixture(root, {
                "etc/kubernetes/pki/sa.pub": self.materials["test/wrong-public"],
            })
            verifier = ControlPlaneRestoreArtifactVerifier(Identities(identity), root / "tmp")
            with patch("scripts.operations.protection.control_plane_restore_artifact.shutil.which",
                       side_effect=lambda name: "/usr/bin/age" if name == "age" else OPENSSL_BIN), patch(
                "scripts.operations.protection.control_plane_restore_artifact.subprocess.Popen",
                side_effect=_popen_with_age_payload(clear),
            ):
                with self.assertRaises(OperationError) as error:
                    with verifier.open(point, cipher):
                        self.fail("mismatched service-account key must not be yielded")
            self.assertEqual(error.exception.key, "ops.protection.integrity")
            self.assertEqual(list((root / "tmp").iterdir()), [])

    def test_unsupported_point_format_fails_before_resolving_identity(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            root = Path(temporary)
            point, cipher, identity, _clear = self._fixture(root)
            point["formatVersion"] = "unknown"
            identities = Identities(identity)
            verifier = ControlPlaneRestoreArtifactVerifier(identities, root / "tmp")
            with self.assertRaises(OperationError):
                with verifier.open(point, cipher):
                    pass
            self.assertEqual(identities.references, [])


if __name__ == "__main__":
    unittest.main()
