# SPDX-License-Identifier: MIT
"""Private registry for pre-approved isolated PostgreSQL restore targets."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Optional

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import atomic_json, private_directory
from .identity import public_id
from .postgresql_backup import _HOST, _tls_ca_fingerprint


_SECRET = re.compile(r"secret://([a-z0-9.-]+)/([A-Za-z0-9._-]+)@v([1-9][0-9]*)")
_SCHEMA = "postgresql-restore-target/v1"


@dataclass(frozen=True)
class PostgreSQLRestoreTarget:
    restore_target_id: str
    host: str
    port: int
    credential_ref: str
    tls_ca_path: Optional[str]
    isolated: bool = True


class PostgreSQLRestoreTargetStore:
    """Resolve immutable target identities; never accepts arbitrary restore hosts."""

    def __init__(self, directory):
        self.directory = private_directory(Path(directory).expanduser().absolute() / "restore-targets")

    @staticmethod
    def _validate(target_id, host, port, credential_ref, tls_ca_path, isolated):
        public_id(target_id)
        if (not isinstance(host, str) or not _HOST.fullmatch(host)
                or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(credential_ref, str)
                or not _SECRET.fullmatch(credential_ref)
                or _SECRET.fullmatch(credential_ref).group(1) != "postgresql"
                or isolated is not True):
            raise OperationError("ops.protection.postgresql_config")
        try:
            ca_fingerprint = _tls_ca_fingerprint(tls_ca_path)
        except OperationError:
            raise OperationError("ops.protection.postgresql_config") from None
        return ca_fingerprint

    def _path(self, target_id):
        return self.directory / (hashlib.sha256(target_id.encode("utf-8")).hexdigest() + ".json")

    @staticmethod
    def _read_json(path):
        if path.is_symlink():
            raise OperationError("ops.protection.private_file")
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 65536):
                raise OperationError("ops.protection.private_file")
            with closing(os.fdopen(descriptor, "rb")) as stream:
                descriptor = -1
                payload = stream.read(65537)
        except FileNotFoundError:
            raise OperationError("ops.protection.reference_missing") from None
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.reference_invalid") from None
        finally:
            if "descriptor" in locals() and descriptor >= 0:
                os.close(descriptor)
        try:
            record = json.loads(payload.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise OperationError("ops.protection.reference_invalid") from None
        return record

    def _read(self, target_id):
        record = self._read_json(self._path(target_id))
        required = {"schemaVersion", "restoreTargetId", "host", "port", "credentialRef",
                    "tlsCAPath", "tlsCAFingerprint", "isolated"}
        if (not isinstance(record, dict) or set(record) != required
                or record["schemaVersion"] != _SCHEMA or record["restoreTargetId"] != target_id):
            raise OperationError("ops.protection.reference_invalid")
        fingerprint = self._validate(target_id, record["host"], record["port"],
                                     record["credentialRef"], record["tlsCAPath"],
                                     record["isolated"])
        if fingerprint != record["tlsCAFingerprint"]:
            raise OperationError("ops.protection.reference_invalid")
        return record

    def save(self, target_id, *, host, port=5432, credential_ref,
             tls_ca_path=None, isolated=False):
        """Register a fixed isolated target; changed settings require a new target ID."""
        fingerprint = self._validate(target_id, host, port, credential_ref,
                                     tls_ca_path, isolated)
        record = {"schemaVersion": _SCHEMA, "restoreTargetId": target_id,
                  "host": host, "port": port, "credentialRef": credential_ref,
                  "tlsCAPath": tls_ca_path, "tlsCAFingerprint": fingerprint,
                  "isolated": True}
        path = self._path(target_id)
        lock_name = "restore-target-" + hashlib.sha256(target_id.encode("utf-8")).hexdigest()[:40]
        with exclusive_lock(self.directory, lock_name):
            if path.exists() or path.is_symlink():
                if self._read(target_id) != record:
                    raise OperationError("ops.protection.reference_conflict")
                return path
            atomic_json(path, record)
        return path

    def resolve(self, target_id):
        record = self._read(target_id)
        return PostgreSQLRestoreTarget(
            restore_target_id=record["restoreTargetId"], host=record["host"],
            port=record["port"], credential_ref=record["credentialRef"],
            tls_ca_path=record["tlsCAPath"], isolated=record["isolated"],
        )

    def list(self):
        targets = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                record = self._read_json(path)
                target_id = record.get("restoreTargetId") if isinstance(record, dict) else None
                public_id(target_id)
                if path != self._path(target_id):
                    raise OperationError("ops.protection.reference_invalid")
                self._read(target_id)
                targets.append(self.resolve(target_id))
            except OperationError:
                raise
            except (OSError, UnicodeError, ValueError, TypeError):
                raise OperationError("ops.protection.reference_invalid") from None
        return tuple(targets)
