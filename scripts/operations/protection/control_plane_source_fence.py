# SPDX-License-Identifier: MIT
"""Verify a physical power isolation statement signed by an independent operator."""
import base64
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile

from ..models import OperationError
from .control_plane_source_probe import ControlPlaneSourceIsolationReport, _api_vip_addresses
from .control_plane_source_target import ControlPlaneSourceTargetStore
from .identity import public_id, utc_timestamp
from .recovery_point import read_manifest
from .reference_store import ProtectedReferenceStore

_PROFILE = "control-plane-source-fence-profile/v1"
_EVIDENCE = "control-plane-source-fence-evidence/v1"
_NAMESPACE = "atlas-kubekit-control-plane-fence"
_PRINCIPAL = "atlas-fencing-authority"
_FAILURE = "ops.protection.control_plane_source_isolation"
_MAX_BYTES = 16384


def _read_file(value):
    if not isinstance(value, (str, Path)) or not value:
        raise OperationError("ops.protection.private_file")
    path = Path(value).expanduser().absolute()
    try:
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise OperationError("ops.protection.private_file")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or not 1 <= info.st_size <= _MAX_BYTES):
                raise OperationError("ops.protection.private_file")
            data = stream.read(_MAX_BYTES + 1)
        if not 1 <= len(data) <= _MAX_BYTES:
            raise OperationError("ops.protection.private_file")
        return data
    except OSError:
        raise OperationError("ops.protection.private_file") from None


def _ed25519_public_key(data):
    try:
        fields = data.decode("ascii").strip().splitlines()
        if len(fields) != 1:
            raise ValueError()
        kind, material, *_ = fields[0].split()
        binary = base64.b64decode(material, validate=True)
        prefix = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
        if kind != "ssh-ed25519" or len(binary) != len(prefix) + 32 or not binary.startswith(prefix):
            raise ValueError()
        return kind + " " + base64.b64encode(binary).decode("ascii")
    except ValueError:
        raise OperationError("ops.protection.reference_invalid") from None


def _source_binding(source):
    return {
        "clusterIdentity": source.cluster_identity, "sourceTargetId": source.source_target_id,
        "sourceHost": source.host, "sourceHostKeyFingerprint": source.host_key_fingerprint,
        "sourceApiVIP": source.api_vip,
    }


class ControlPlaneSourceFenceStore(ProtectedReferenceStore):
    """Keep an immutable public signer and physical asset bound to the source registration."""

    def register(self, cluster_identity, source_target_id, asset_id, signer_key_file):
        public_id(asset_id)
        source = ControlPlaneSourceTargetStore(self.directory).resolve(cluster_identity)
        if source.source_target_id != source_target_id:
            raise OperationError("ops.protection.reference_missing")
        key = _ed25519_public_key(_read_file(signer_key_file))
        record = dict(_source_binding(source), schemaVersion=_PROFILE, assetId=asset_id, signerKey=key)
        return self._save("source-fences", cluster_identity, record, _PROFILE)

    def resolve_fence(self, source):
        record = self._read("source-fences", source.cluster_identity, _PROFILE)
        binding = _source_binding(source)
        if (record.keys() != binding.keys() | {"schemaVersion", "assetId", "signerKey"}
                or any(record[name] != expected for name, expected in binding.items())
                or not isinstance(record["signerKey"], str)
                or _ed25519_public_key(record["signerKey"].encode()) != record["signerKey"]):
            raise OperationError(_FAILURE)
        public_id(record["assetId"])
        return record


def _verify_signature(payload, signature, public_key):
    try:
        with tempfile.TemporaryDirectory(prefix="atlas-source-fence-") as directory:
            signers = Path(directory) / "allowed-signers"
            detached = Path(directory) / "evidence.sig"
            signers.write_text(_PRINCIPAL + " " + public_key + "\n", encoding="ascii")
            detached.write_bytes(signature)
            result = subprocess.run(
                ["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", _PRINCIPAL,
                 "-n", _NAMESPACE, "-s", str(detached)],
                input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, check=False,
            )
        if result.returncode != 0:
            raise OperationError(_FAILURE)
    except (OSError, subprocess.SubprocessError):
        raise OperationError(_FAILURE) from None


def _port_listening(address, port):
    try:
        with socket.create_connection((address, port), timeout=2):
            return True
    except (ConnectionRefusedError, TimeoutError):
        return False
    except OSError as error:
        if error.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN):
            return False
        raise OperationError(_FAILURE) from None


class SignedPhysicalSourceIsolationProbe:
    """Check a signed statement and reject any contradictory live source endpoint."""

    def __init__(self, profiles, evidence_path, *, clock=None, port_listening=_port_listening,
                 resolve_addresses=_api_vip_addresses):
        self.profiles = profiles
        self.payload = _read_file(evidence_path)
        self.signature = _read_file(str(evidence_path) + ".sig")
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.port_listening = port_listening
        self.resolve_addresses = resolve_addresses

    def inspect(self, manifest, source):
        point = read_manifest(manifest)
        if point["objectKind"] != "control-plane" or point["clusterIdentity"] != source.cluster_identity:
            raise OperationError(_FAILURE)
        return self.inspect_registered_source(source)

    def inspect_registered_source(self, source):
        authority = self.profiles.resolve_fence(source)
        _verify_signature(self.payload, self.signature, authority["signerKey"])
        binding = dict(_source_binding(source), schemaVersion=_EVIDENCE,
                       assetId=authority["assetId"], state="physically-disconnected")
        try:
            def unique_fields(pairs):
                fields = dict(pairs)
                if len(fields) != len(pairs):
                    raise ValueError()
                return fields

            evidence = json.loads(self.payload, object_pairs_hook=unique_fields)
            issued = utc_timestamp(evidence["observedAt"])
            expires = utc_timestamp(evidence["expiresAt"])
            if (evidence.keys() != binding.keys() | {"observedAt", "expiresAt"}
                    or any(evidence[name] != value for name, value in binding.items())
                    or expires - issued > timedelta(minutes=30)
                    or not issued <= self.clock() < expires):
                raise ValueError()
        except (TypeError, AttributeError, ValueError, KeyError, OperationError):
            raise OperationError(_FAILURE) from None
        endpoints = {(address, port) for name, port in (
            (source.host, source.ssh_port), (source.host, 6443), (source.api_vip, 6443),
        ) for address in self.resolve_addresses(name)}
        if not endpoints or any(self.port_listening(*endpoint) for endpoint in sorted(endpoints)):
            raise OperationError(_FAILURE)
        if not issued <= self.clock() < expires:
            raise OperationError(_FAILURE)
        evidence_id = "fence-" + hashlib.sha256(self.payload + b"\0" + self.signature).hexdigest()
        return ControlPlaneSourceIsolationReport(
            source.source_target_id, source.cluster_identity, source.api_vip, source.host,
            source.host_key_fingerprint,
            ("registered-physical-asset", "independent-fence-signature", "current-fence-evidence",
             "no-source-listener-detected"),
            evidence_id=evidence_id, asset_id=authority["assetId"], expires_at=evidence["expiresAt"],
        )
