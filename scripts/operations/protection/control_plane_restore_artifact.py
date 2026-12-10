# SPDX-License-Identifier: MIT
"""Decrypt and validate one selected control-plane artifact before target access."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time

from .. import backup, backup_verification
from ..models import OperationError
from ..reporting import private_directory
from scripts.lib.archive import indexed_tar
from scripts.lib.archive import ArchiveFormatError, ArchiveLimitError
from .age_archive import verify as verify_ciphertext
from .control_plane_backup import FORMAT_VERSION
from .recovery_point import RecoveryPointManifest, read_manifest


_RESTORE_REQUIRED_PATHS = frozenset((
    # kubeadm configuration from the deployment plan is needed to rebuild the
    # target endpoint and network settings without trusting an arbitrary input.
    "var/lib/k8s-deploy/cluster.conf",
    # The first supported profile uses kubeadm with stacked etcd. Restoring the
    # snapshot alone is insufficient: kubeadm must recreate target-specific
    # certificates and static-pod manifests using the original signing roots.
    "etc/kubernetes/pki/ca.crt",
    "etc/kubernetes/pki/ca.key",
    "etc/kubernetes/pki/front-proxy-ca.crt",
    "etc/kubernetes/pki/front-proxy-ca.key",
    "etc/kubernetes/pki/sa.key",
    "etc/kubernetes/pki/sa.pub",
    "etc/kubernetes/pki/etcd/ca.crt",
    "etc/kubernetes/pki/etcd/ca.key",
    "etc/kubernetes/manifests/etcd.yaml",
    "etc/kubernetes/manifests/kube-apiserver.yaml",
    "etc/kubernetes/manifests/kube-controller-manager.yaml",
    "etc/kubernetes/manifests/kube-scheduler.yaml",
))
_RESTORE_MAX_MATERIAL_BYTES = 1024 * 1024
_RESTORE_CONFIG_SCALARS = frozenset((
    "CLUSTER_NAME", "SSH_USER", "PROFILE", "CLUSTER_PURPOSE", "VIP",
    "APP_INGRESS_VIP", "LB_STATS_ALLOWED_CIDR", "LOCAL_REGISTRY_HOST",
    "K8S_IMAGE_REPOSITORY", "API_PORT", "VRRP_ID", "POD_CIDR", "SVC_CIDR",
    "AUTH_PASS", "NODE_IDENTITY_SOURCE",
))
_RESTORE_CONFIG_ARRAYS = frozenset((
    "IP", "NODE_IFACE", "NODE_HOME", "PUB", "DISK", "NODE_IDENTITY_PIN",
))


@dataclass(frozen=True)
class ControlPlaneRestoreTopology:
    """Authenticated source topology fields needed to build a destination control plane."""
    nodes: tuple[str, ...]
    node_addresses: tuple[tuple[str, str], ...]
    api_vip: str
    api_port: int
    pod_cidr: str
    service_cidr: str
    profile: str
    purpose: str
    image_repository: str


def _restore_config_value(raw):
    try:
        values = shlex.split(raw, posix=True)
    except ValueError:
        raise OperationError("ops.protection.integrity") from None
    if len(values) != 1:
        raise OperationError("ops.protection.integrity")
    return values[0]


def _parse_restore_cluster_config(payload):
    """Parse only the installer-generated data format; never source shell text."""
    if not isinstance(payload, bytes) or not payload or len(payload) > _RESTORE_MAX_MATERIAL_BYTES:
        raise OperationError("ops.protection.integrity")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise OperationError("ops.protection.integrity") from None
    values = {}
    arrays = {}
    nodes = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("NODES="):
            if nodes is not None or not line.endswith(")") or not line.startswith("NODES=("):
                raise OperationError("ops.protection.integrity")
            try:
                nodes = shlex.split(line[len("NODES=("):-1], posix=True)
            except ValueError:
                raise OperationError("ops.protection.integrity") from None
            continue
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)(?:\[([a-z][a-z0-9_-]*)\])?=(.*)", line)
        if not match:
            raise OperationError("ops.protection.integrity")
        name, index, raw_value = match.groups()
        value = _restore_config_value(raw_value)
        if index is None:
            if name not in _RESTORE_CONFIG_SCALARS or name in values:
                raise OperationError("ops.protection.integrity")
            values[name] = value
        else:
            if name not in _RESTORE_CONFIG_ARRAYS or index in arrays.setdefault(name, {}):
                raise OperationError("ops.protection.integrity")
            arrays[name][index] = value

    required = {"PROFILE", "VIP", "API_PORT", "POD_CIDR", "SVC_CIDR",
                "K8S_IMAGE_REPOSITORY"}
    if nodes is None or not required.issubset(values) or len(nodes) != len(set(nodes)):
        raise OperationError("ops.protection.integrity")
    if (not nodes or any(not re.fullmatch(r"(?:lb[1-2]|cp[1-3]|w[1-9][0-9]?)", node)
                         for node in nodes)
            or not any(node.startswith("lb") for node in nodes)
            or nodes.count("cp1") != 1
            or any(node.startswith("cp") and node != "cp1" for node in nodes)):
        # C2 v1 restores only one kubeadm control plane with local stacked etcd.
        raise OperationError("ops.protection.integrity")
    addresses = arrays.get("IP", {})
    if (set(addresses) != set(nodes)
            or any(set(indexed) - set(nodes) for indexed in arrays.values())):
        raise OperationError("ops.protection.integrity")
    try:
        node_ips = {node: ipaddress.IPv4Address(addresses[node]) for node in nodes}
        vip = ipaddress.IPv4Address(values["VIP"])
        api_port = int(values["API_PORT"])
        pod = ipaddress.IPv4Network(values["POD_CIDR"], strict=True)
        service = ipaddress.IPv4Network(values["SVC_CIDR"], strict=True)
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError):
        raise OperationError("ops.protection.integrity") from None
    if (any(address.is_unspecified or address.is_multicast or address.is_loopback
            or address.is_link_local for address in node_ips.values())
            or len(set(node_ips.values())) != len(node_ips)
            or vip in set(node_ips.values()) or vip.is_unspecified or vip.is_multicast
            or vip.is_loopback or vip.is_link_local
            or not 1 <= api_port <= 65535
            or pod.version != 4 or service.version != 4 or pod.overlaps(service)):
        raise OperationError("ops.protection.integrity")
    if values["PROFILE"] not in ("standard", "test"):
        raise OperationError("ops.protection.integrity")
    if values.get("CLUSTER_PURPOSE", "application") not in ("application", "monitoring"):
        raise OperationError("ops.protection.integrity")
    image_repository = values["K8S_IMAGE_REPOSITORY"]
    if (len(image_repository) > 255
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?(?:/[A-Za-z0-9._-]+)*",
                image_repository)):
        raise OperationError("ops.protection.integrity")
    return ControlPlaneRestoreTopology(
        nodes=tuple(nodes),
        node_addresses=tuple((node, str(node_ips[node])) for node in nodes),
        api_vip=str(vip), api_port=api_port, pod_cidr=str(pod),
        service_cidr=str(service), profile=values["PROFILE"],
        purpose=values.get("CLUSTER_PURPOSE", "application"),
        image_repository=image_repository,
    )


def _openssl(args, payload):
    executable = shutil.which("openssl")
    if executable is None:
        raise OperationError("ops.protection.integrity")
    try:
        result = subprocess.run(
            [executable, *args], input=payload, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=15, check=False, close_fds=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise OperationError("ops.protection.integrity") from None
    if result.returncode or len(result.stdout) > _RESTORE_MAX_MATERIAL_BYTES:
        raise OperationError("ops.protection.integrity")
    return result.stdout


def _verify_certificate_key_pair(certificate, private_key):
    cert_public = _openssl(["x509", "-pubkey", "-noout"], certificate)
    cert_public_der = _openssl(["pkey", "-pubin", "-outform", "DER"], cert_public)
    key_public_der = _openssl(
        ["pkey", "-passin", "pass:", "-pubout", "-outform", "DER"], private_key,
    )
    if not cert_public_der or cert_public_der != key_public_der:
        raise OperationError("ops.protection.integrity")
    constraints = _openssl(["x509", "-noout", "-ext", "basicConstraints"], certificate)
    if b"CA:TRUE" not in constraints:
        raise OperationError("ops.protection.integrity")
    _openssl(["x509", "-noout", "-checkend", "0"], certificate)


def _verify_service_account_pair(private_key, public_key):
    private_public_der = _openssl(
        ["pkey", "-passin", "pass:", "-pubout", "-outform", "DER"], private_key,
    )
    public_der = _openssl(["pkey", "-pubin", "-outform", "DER"], public_key)
    if not private_public_der or private_public_der != public_der:
        raise OperationError("ops.protection.integrity")


@dataclass(frozen=True)
class VerifiedControlPlaneArtifact:
    """Private decrypted tar path and its validated embedded backup manifest."""
    archive_path: Path
    archive_manifest: dict
    source_topology: ControlPlaneRestoreTopology


class ControlPlaneAgeIdentityResolver:
    def resolve(self, recovery_key_ref: str) -> Path:
        """Resolve one versioned key reference to an owner-only identity file."""


class ControlPlaneRestoreArtifactVerifier:
    """Keep plaintext under a private temporary lifetime and fail closed on metadata drift."""

    def __init__(self, identities: ControlPlaneAgeIdentityResolver, temporary_directory):
        self.identities = identities
        self.directory = private_directory(temporary_directory)

    @staticmethod
    def _identity(path):
        path = Path(path).expanduser().absolute()
        try:
            if any(parent.is_symlink() for parent in (path, *path.parents)):
                raise OperationError("ops.protection.private_file")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
            finally:
                os.close(fd)
            if (not path.is_file() or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 1 <= info.st_size <= 65536):
                raise OperationError("ops.protection.private_file")
            return path
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.private_file") from None

    @staticmethod
    def _validate(point: RecoveryPointManifest, archive):
        point = read_manifest(point)
        if (point["objectKind"] != "control-plane"
                or point["formatVersion"] != FORMAT_VERSION
                or not re.fullmatch(r"etcd-[0-9]+(?:-[0-9]+){1,2}", point["engineVersion"])):
            raise OperationError("ops.protection.integrity")
        etcd_version = point["engineVersion"][len("etcd-"):].replace("-", ".")
        try:
            envelope_manifest = backup_verification.validate_archive(
                archive,
                {
                    "runId": point["runId"],
                    "scope": "control-plane",
                    "coverage": {"configuration": True, "etcd": True,
                                 "volumes": False, "applications": False},
                    "clusterIdentity": point["clusterIdentity"],
                },
                unbound=("sourceFingerprint",),
                expected={
                    "toolVersion": point["engineVersion"],
                    "etcdVersion": etcd_version,
                    "clusterIdentity": point["clusterIdentity"],
                    "scope": "control-plane",
                },
            )
        except OperationError:
            raise
        records = {record.get("path"): record for record in envelope_manifest.get("files", [])
                   if isinstance(record, dict)}
        if (not _RESTORE_REQUIRED_PATHS.issubset(records)
                or any(records[path].get("size", 0) <= 0
                       or records[path].get("size", 0) > _RESTORE_MAX_MATERIAL_BYTES
                       for path in _RESTORE_REQUIRED_PATHS)):
            # An authenticated and intact archive can still be unusable for a
            # kubeadm restore (for example, external CA mode omits ca.key).
            # Fail before source/target discovery or any remote side effect.
            raise OperationError("ops.protection.integrity")

        def material(path):
            member = archive.getmember("payload/" + path)
            with archive.extractfile(member) as stream:
                value = stream.read(_RESTORE_MAX_MATERIAL_BYTES + 1)
            if len(value) != member.size or len(value) > _RESTORE_MAX_MATERIAL_BYTES:
                raise OperationError("ops.protection.integrity")
            return value

        topology = _parse_restore_cluster_config(
            material("var/lib/k8s-deploy/cluster.conf"))

        for root in ("ca", "front-proxy-ca", "etcd/ca"):
            prefix = "etc/kubernetes/pki/" + root
            _verify_certificate_key_pair(
                material(prefix + ".crt"), material(prefix + ".key"),
            )
        _verify_service_account_pair(
            material("etc/kubernetes/pki/sa.key"),
            material("etc/kubernetes/pki/sa.pub"),
        )
        if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+",
                            envelope_manifest.get("kubernetesVersion", "")):
            raise OperationError("ops.protection.integrity")
        return envelope_manifest, topology

    @contextmanager
    def open(self, raw_point, artifact_path):
        point = read_manifest(raw_point)
        artifact = Path(artifact_path).expanduser().absolute()
        if (point["objectKind"] != "control-plane"
                or point["formatVersion"] != FORMAT_VERSION
                or not re.fullmatch(r"etcd-[0-9]+(?:-[0-9]+){1,2}", point["engineVersion"])
                or artifact.name != point["artifact"].get("fileName")):
            raise OperationError("ops.protection.s3_artifact")
        verify_ciphertext({
            "path": str(artifact), "size": point["artifact"]["size"],
            "sha256": point["artifact"]["sha256"],
        })
        try:
            identity = self._identity(self.identities.resolve(point["artifact"]["recoveryKeyRef"]))
        except OperationError:
            raise
        except Exception:
            raise OperationError("ops.protection.reference_missing") from None
        age = shutil.which("age")
        if age is None:
            raise OperationError("ops.protection.postgresql_tool")
        with tempfile.TemporaryDirectory(prefix="atlas-cp-restore-verify-",
                                         dir=self.directory) as temporary:
            os.chmod(temporary, 0o700)
            plaintext = Path(temporary) / "payload.tar"
            fd = os.open(plaintext, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "wb") as output:
                    process = None
                    try:
                        process = subprocess.Popen(
                            [age, "--decrypt", "--identity", str(identity), str(artifact)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, close_fds=True,
                        )
                        total = 0
                        deadline = time.monotonic() + 1800
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise subprocess.TimeoutExpired([age, "--decrypt"], 1800)
                            import selectors
                            with selectors.DefaultSelector() as selector:
                                selector.register(process.stdout, selectors.EVENT_READ)
                                if not selector.select(min(remaining, 5)):
                                    if process.poll() is not None:
                                        break
                                    continue
                            block = process.stdout.read(1024 * 1024)
                            if not block:
                                break
                            total += len(block)
                            if total > backup.MAX_BYTES:
                                raise OperationError("ops.error.limit")
                            output.write(block)
                        result = process.wait(timeout=1800)
                        if result:
                            raise OperationError("ops.protection.recovery_key_rejected")
                        output.flush()
                        os.fsync(output.fileno())
                    except OperationError:
                        if process is not None and process.poll() is None:
                            process.kill()
                            process.wait()
                        raise
                    except (OSError, subprocess.SubprocessError):
                        if process is not None:
                            if process.poll() is None:
                                process.kill()
                            process.wait()
                        raise OperationError("ops.protection.recovery_key_rejected") from None
                    finally:
                        if process is not None and process.stdout:
                            process.stdout.close()
            except OperationError:
                raise
            except OSError:
                raise OperationError("ops.protection.private_file") from None
            try:
                with indexed_tar(plaintext, backup.MAX_BYTES,
                                 max_members=backup.MAX_FILES + 2) as archive:
                    inner, topology = self._validate(point, archive)
            except OperationError:
                raise
            except (ArchiveFormatError, ArchiveLimitError, tarfile.TarError,
                    KeyError, TypeError, ValueError, OSError, EOFError):
                raise OperationError("ops.protection.integrity") from None
            yield VerifiedControlPlaneArtifact(plaintext, inner, topology)
