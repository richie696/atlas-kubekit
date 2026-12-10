# SPDX-License-Identifier: MIT
"""Resolve versioned recovery keys to externally protected private age files."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import atomic_json, private_directory


_KEY_REF = re.compile(r"age/[A-Za-z0-9._-]+@v[1-9][0-9]*")
_RECIPIENT = re.compile(r"age1[0-9a-z]{50,60}")
_SCHEMA = "age-private-identity-reference/v1"


class AgePrivateIdentityStore:
    """Keep only an immutable path mapping; private identity bytes remain external."""

    def __init__(self, directory):
        self.directory = private_directory(Path(directory).expanduser().absolute() /
                                           "recovery-identities")

    @staticmethod
    def _reference(reference):
        if not isinstance(reference, str) or not _KEY_REF.fullmatch(reference):
            raise OperationError("ops.protection.reference_invalid")

    @staticmethod
    def _private_file(value):
        path = Path(value).expanduser().absolute()
        try:
            if any(parent.is_symlink() for parent in (path, *path.parents)):
                raise OperationError("ops.protection.private_file")
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            os.close(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or not 1 <= info.st_size <= 65536):
                raise OperationError("ops.protection.private_file")
            return path
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.private_file") from None

    @staticmethod
    def _recipient(identity_path):
        age_keygen = shutil.which("age-keygen")
        if age_keygen is None:
            raise OperationError("ops.protection.postgresql_tool")
        try:
            result = subprocess.run(
                [age_keygen, "-y", str(identity_path)], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise OperationError("ops.protection.reference_invalid") from None
        if result.returncode:
            raise OperationError("ops.protection.reference_invalid")
        try:
            lines = result.stdout.decode("ascii").splitlines()
        except UnicodeError:
            raise OperationError("ops.protection.reference_invalid") from None
        recipients = [line.strip() for line in lines if _RECIPIENT.fullmatch(line.strip())]
        if len(recipients) != 1:
            raise OperationError("ops.protection.reference_invalid")
        return recipients[0]

    def _path(self, reference):
        return self.directory / (hashlib.sha256(reference.encode("utf-8")).hexdigest() + ".json")

    @staticmethod
    def _read_file(path):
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
            return json.loads(payload.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise OperationError("ops.protection.reference_invalid") from None

    def register(self, reference, identity_path):
        self._reference(reference)
        path = self._private_file(identity_path)
        recipient = self._recipient(path)
        record = {"schemaVersion": _SCHEMA, "reference": reference,
                  "identityPath": str(path), "recipient": recipient}
        destination = self._path(reference)
        lock_name = "age-identity-" + hashlib.sha256(reference.encode("utf-8")).hexdigest()[:40]
        with exclusive_lock(self.directory, lock_name):
            if destination.exists() or destination.is_symlink():
                if self._read_file(destination) != record:
                    raise OperationError("ops.protection.reference_conflict")
                return destination
            atomic_json(destination, record)
        return destination

    def resolve(self, reference):
        self._reference(reference)
        record = self._read_file(self._path(reference))
        if (not isinstance(record, dict)
                or set(record) != {"schemaVersion", "reference", "identityPath", "recipient"}
                or record["schemaVersion"] != _SCHEMA or record["reference"] != reference
                or not isinstance(record["identityPath"], str)
                or not isinstance(record["recipient"], str)
                or not _RECIPIENT.fullmatch(record["recipient"])):
            raise OperationError("ops.protection.reference_invalid")
        identity = self._private_file(record["identityPath"])
        if self._recipient(identity) != record["recipient"]:
            raise OperationError("ops.protection.reference_invalid")
        return identity
