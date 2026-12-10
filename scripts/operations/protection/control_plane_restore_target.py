# SPDX-License-Identifier: MIT
"""Private, immutable registry for isolated control-plane restore targets."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import ipaddress
import base64
import binascii
import json
import os
from pathlib import Path
import re
import stat

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import atomic_json, private_directory
from .identity import public_id


_SCHEMA = "control-plane-restore-target/v1"
_HOST = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|(?:[0-9]{1,3}\.){3}[0-9]{1,3})")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}\$?")
_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")


@dataclass(frozen=True)
class ControlPlaneTarget:
    restore_target_id: str
    host: str
    ssh_user: str
    ssh_port: int
    host_key_fingerprint: str
    ssh_identity_file: str
    api_vip: str
    data_directory: str
    isolated: bool = True


class ControlPlaneRestoreTargetStore:
    """Resolve only pre-registered targets; SSH host and remote paths are never request input."""

    def __init__(self, directory):
        self.directory = private_directory(Path(directory).expanduser().absolute() / "restore-targets")

    @staticmethod
    def _identity_file(path):
        if not isinstance(path, str) or not path or "\x00" in path:
            raise OperationError("ops.protection.reference_invalid")
        file = Path(path).expanduser().absolute()
        try:
            if any(parent.is_symlink() for parent in (file, *file.parents)) or file.is_symlink():
                raise OperationError("ops.protection.private_file")
            descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) & 0o077
                        or not 1 <= info.st_size <= 1024 * 1024):
                    raise OperationError("ops.protection.private_file")
            finally:
                os.close(descriptor)
        except FileNotFoundError:
            raise OperationError("ops.protection.reference_missing") from None
        except OSError:
            raise OperationError("ops.protection.private_file") from None
        return str(file)

    @classmethod
    def _validate(cls, target_id, host, ssh_user, ssh_port, host_key_fingerprint,
                  ssh_identity_file, api_vip, isolated):
        public_id(target_id)
        for address in (host, api_vip):
            if isinstance(address, str) and re.fullmatch(r"[0-9.]+", address):
                try:
                    ipaddress.IPv4Address(address)
                except ipaddress.AddressValueError:
                    raise OperationError("ops.protection.control_plane_config") from None
        if (not isinstance(host, str) or not _HOST.fullmatch(host)
                or not isinstance(api_vip, str) or not _HOST.fullmatch(api_vip)
                or not isinstance(ssh_user, str) or not _USER.fullmatch(ssh_user)
                or type(ssh_port) is not int or not 1 <= ssh_port <= 65535
                or not isinstance(host_key_fingerprint, str)
                or not _FINGERPRINT.fullmatch(host_key_fingerprint)
                or isolated is not True):
            raise OperationError("ops.protection.control_plane_config")
        try:
            fingerprint_bytes = base64.b64decode(host_key_fingerprint[7:] + "=", validate=True)
        except (binascii.Error, ValueError):
            raise OperationError("ops.protection.control_plane_config") from None
        if len(fingerprint_bytes) != 32:
            raise OperationError("ops.protection.control_plane_config")
        identity_file = cls._identity_file(ssh_identity_file)
        # Remote writes are confined to a target-specific, product-owned directory.
        data_directory = "/var/lib/atlas-kubekit/control-plane-restore/" + target_id
        return identity_file, data_directory

    def _path(self, target_id):
        return self.directory / (hashlib.sha256(target_id.encode("utf-8")).hexdigest() + ".json")

    @staticmethod
    def _read_json(path):
        if path.is_symlink():
            raise OperationError("ops.protection.private_file")
        descriptor = -1
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 65536):
                raise OperationError("ops.protection.private_file")
            with closing(os.fdopen(descriptor, "rb")) as stream:
                descriptor = -1
                raw = stream.read(65537)
        except FileNotFoundError:
            raise OperationError("ops.protection.reference_missing") from None
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.reference_invalid") from None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise OperationError("ops.protection.reference_invalid") from None

    def _read(self, target_id):
        record = self._read_json(self._path(target_id))
        required = {"schemaVersion", "restoreTargetId", "host", "sshUser", "sshPort",
                    "hostKeyFingerprint", "sshIdentityFile", "apiVIP", "dataDirectory",
                    "isolated"}
        if (not isinstance(record, dict) or set(record) != required
                or record["schemaVersion"] != _SCHEMA or record["restoreTargetId"] != target_id):
            raise OperationError("ops.protection.reference_invalid")
        identity_file, data_directory = self._validate(
            target_id, record["host"], record["sshUser"], record["sshPort"],
            record["hostKeyFingerprint"], record["sshIdentityFile"], record["apiVIP"],
            record["isolated"],
        )
        if record["sshIdentityFile"] != identity_file or record["dataDirectory"] != data_directory:
            raise OperationError("ops.protection.reference_invalid")
        return record

    def save(self, target_id, *, host, ssh_user, ssh_port, host_key_fingerprint,
             ssh_identity_file, api_vip, isolated=False):
        identity_file, data_directory = self._validate(
            target_id, host, ssh_user, ssh_port, host_key_fingerprint,
            ssh_identity_file, api_vip, isolated,
        )
        record = {"schemaVersion": _SCHEMA, "restoreTargetId": target_id, "host": host,
                  "sshUser": ssh_user, "sshPort": ssh_port,
                  "hostKeyFingerprint": host_key_fingerprint,
                  "sshIdentityFile": identity_file, "apiVIP": api_vip,
                  "dataDirectory": data_directory, "isolated": True}
        path = self._path(target_id)
        lock_name = "cp-restore-target-" + hashlib.sha256(target_id.encode("utf-8")).hexdigest()[:40]
        with exclusive_lock(self.directory, lock_name):
            if path.exists() or path.is_symlink():
                if self._read(target_id) != record:
                    raise OperationError("ops.protection.reference_conflict")
                return path
            atomic_json(path, record)
        return path

    def resolve(self, target_id):
        public_id(target_id)
        record = self._read(target_id)
        return ControlPlaneTarget(
            restore_target_id=target_id, host=record["host"], ssh_user=record["sshUser"],
            ssh_port=record["sshPort"], host_key_fingerprint=record["hostKeyFingerprint"],
            ssh_identity_file=record["sshIdentityFile"], api_vip=record["apiVIP"],
            data_directory=record["dataDirectory"], isolated=record["isolated"],
        )

    def list(self):
        targets = []
        for path in sorted(self.directory.glob("*.json")):
            record = self._read_json(path)
            target_id = record.get("restoreTargetId") if isinstance(record, dict) else None
            public_id(target_id)
            if path != self._path(target_id):
                raise OperationError("ops.protection.reference_invalid")
            targets.append(self.resolve(target_id))
        return tuple(targets)
