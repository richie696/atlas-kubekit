# SPDX-License-Identifier: MIT
"""Local age-backed encryption for credential reference records.

The private identity is stored outside the profile directory with owner-only
permissions. This protects exported/copied profile data; it does not protect
against compromise of the same operating-system account or host.
"""
from contextlib import closing
import base64
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import private_directory


_RECIPIENT = re.compile(rb"age1[0-9a-z]{50,60}")
_MAX_CIPHERTEXT_BYTES = 128 * 1024


class LocalAgeReferenceCipher:
    """Encrypt small profile records to a host-local, owner-only age key."""

    def __init__(self, key_directory):
        self.directory = private_directory(Path(key_directory).expanduser().absolute())
        self.identity = self.directory / "protection-references.agekey"

    @staticmethod
    def _tool(name):
        value = shutil.which(name)
        if value is None:
            raise OperationError("ops.protection.reference_invalid")
        return value

    def _identity(self, *, create=True):
        if self.identity.is_symlink():
            raise OperationError("ops.protection.private_file")
        with exclusive_lock(self.directory, "reference-encryption-key"):
            if not self.identity.exists():
                if not create:
                    raise OperationError("ops.protection.reference_missing")
                keygen = self._tool("age-keygen")
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix=".protection-references.", dir=self.directory,
                )
                os.close(descriptor)
                temporary = Path(temporary_name)
                temporary.unlink()
                try:
                    result = subprocess.run(
                        [keygen, "-o", str(temporary)], stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=15, check=False,
                    )
                    if result.returncode != 0 or temporary.is_symlink():
                        raise OperationError("ops.protection.reference_invalid")
                    os.chmod(temporary, 0o600)
                    info = temporary.stat()
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                            or stat.S_IMODE(info.st_mode) != 0o600
                            or not 1 <= info.st_size <= 4096):
                        raise OperationError("ops.protection.private_file")
                    os.replace(temporary, self.identity)
                except (OSError, subprocess.SubprocessError):
                    raise OperationError("ops.protection.reference_invalid") from None
                finally:
                    temporary.unlink(missing_ok=True)
            return self._validate_identity()

    def _validate_identity(self):
        try:
            descriptor = os.open(self.identity, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            with closing(os.fdopen(descriptor, "rb")) as stream:
                payload = stream.read(4097)
        except OSError:
            raise OperationError("ops.protection.private_file") from None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or len(payload) > 4096):
            raise OperationError("ops.protection.private_file")
        keygen = self._tool("age-keygen")
        try:
            result = subprocess.run(
                [keygen, "-y", str(self.identity)], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise OperationError("ops.protection.reference_invalid") from None
        recipients = [line.strip() for line in result.stdout.splitlines()
                      if _RECIPIENT.fullmatch(line.strip())]
        if result.returncode != 0 or len(recipients) != 1:
            raise OperationError("ops.protection.reference_invalid")
        return recipients[0]

    def encrypt(self, plaintext):
        if not isinstance(plaintext, bytes) or not plaintext or len(plaintext) > 64 * 1024:
            raise OperationError("ops.protection.reference_invalid")
        recipient = self._identity()
        age = self._tool("age")
        try:
            result = subprocess.run(
                [age, "--encrypt", "--recipient", recipient], input=plaintext,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise OperationError("ops.protection.reference_invalid") from None
        if (result.returncode != 0 or not result.stdout
                or len(result.stdout) > _MAX_CIPHERTEXT_BYTES):
            raise OperationError("ops.protection.reference_invalid")
        return result.stdout

    def decrypt(self, ciphertext):
        if (not isinstance(ciphertext, bytes) or not ciphertext
                or len(ciphertext) > _MAX_CIPHERTEXT_BYTES):
            raise OperationError("ops.protection.reference_invalid")
        self._identity(create=False)
        age = self._tool("age")
        try:
            result = subprocess.run(
                [age, "--decrypt", "--identity", str(self.identity)], input=ciphertext,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise OperationError("ops.protection.reference_invalid") from None
        if result.returncode != 0 or len(result.stdout) > 64 * 1024:
            raise OperationError("ops.protection.reference_invalid")
        return result.stdout


def encode_ciphertext(ciphertext):
    return {"storageFormat": "age-encrypted-reference/v1",
            "ciphertext": base64.b64encode(ciphertext).decode("ascii")}


def decode_ciphertext(record):
    import binascii

    if (not isinstance(record, dict)
            or set(record) != {"storageFormat", "ciphertext"}
            or record.get("storageFormat") != "age-encrypted-reference/v1"
            or not isinstance(record.get("ciphertext"), str)):
        raise OperationError("ops.protection.reference_invalid")
    try:
        ciphertext = base64.b64decode(record["ciphertext"], validate=True)
    except (binascii.Error, ValueError):
        raise OperationError("ops.protection.reference_invalid") from None
    if not ciphertext or len(ciphertext) > _MAX_CIPHERTEXT_BYTES:
        raise OperationError("ops.protection.reference_invalid")
    return ciphertext
