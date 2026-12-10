# SPDX-License-Identifier: MIT
"""Stage one verified C2 archive through the registered pinned-SSH target."""
from dataclasses import dataclass
import base64
import hashlib
import os
from pathlib import Path
import re
import stat

from .. import backup
from ..models import OperationError
from .identity import public_id


_TARGET_ROOT = "/var/lib/atlas-kubekit/control-plane-restore/"
_REMOTE_RECEIVER = r'''import hashlib, os, re, stat, sys
base, expected_size, expected_hash = sys.argv[1], int(sys.argv[2]), sys.argv[3]
prefix = "/var/lib/atlas-kubekit/control-plane-restore/"
if (not base.startswith(prefix) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", base[len(prefix):])
        or not 1 <= expected_size <= 4 * 1024**3 or not re.fullmatch(r"[a-f0-9]{64}", expected_hash)):
    raise SystemExit(2)
parts = base.strip("/").split("/") + ["incoming"]
fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
managed = False
created = []
staged = False
try:
    for index, part in enumerate(parts):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", part):
            raise SystemExit(2)
        try:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except FileNotFoundError:
            os.mkdir(part, 0o700, dir_fd=fd)
            if part in (base.rsplit("/", 1)[-1], "incoming"):
                created.append((os.dup(fd), part))
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        info = os.fstat(child)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or (managed and info.st_mode & 0o077):
            os.close(child)
            raise SystemExit(3)
        if part == "atlas-kubekit" and index >= 2:
            managed = True
        if part == base.rsplit("/", 1)[-1]:
            if any(os.listdir(child)):
                os.close(child)
                raise SystemExit(4)
        os.close(fd)
        fd = child
    name = "payload.tar"
    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                  0o600, dir_fd=fd)
    digest = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(out, "wb", closefd=True) as stream:
            while True:
                block = sys.stdin.buffer.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > expected_size:
                    raise SystemExit(5)
                digest.update(block)
                stream.write(block)
            stream.flush()
            os.fsync(stream.fileno())
        if total != expected_size or digest.hexdigest() != expected_hash:
            raise SystemExit(6)
        staged = True
    except BaseException:
        try:
            os.unlink(name, dir_fd=fd)
        except OSError:
            pass
        raise
except BaseException:
    if not staged:
        for parent, part in reversed(created):
            try:
                os.rmdir(part, dir_fd=parent)
            except OSError:
                pass
    raise
finally:
    for parent, _part in created:
        os.close(parent)
    os.close(fd)
'''


@dataclass(frozen=True)
class StagedControlPlaneArtifact:
    path: str
    size: int
    sha256: str


class ControlPlaneRestoreArtifactStager:
    """Copy only the verified archive into the registered target's fixed stage path."""

    def __init__(self, ssh):
        self.ssh = ssh

    @staticmethod
    def _archive_file(verified_artifact):
        try:
            path = Path(verified_artifact.archive_path).expanduser().absolute()
            if any(parent.is_symlink() for parent in (path, *path.parents)):
                raise OperationError("ops.protection.private_file")
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) & 0o077
                        or not 1 <= info.st_size <= backup.MAX_BYTES):
                    raise OperationError("ops.protection.private_file")
                digest = hashlib.sha256()
                with os.fdopen(descriptor, "rb") as stream:
                    descriptor = -1
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                return path, info.st_size, digest.hexdigest()
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.private_file") from None

    def stage(self, verified_artifact, target):
        target_id = getattr(target, "restore_target_id", None)
        public_id(target_id)
        expected_directory = _TARGET_ROOT + target_id
        if (getattr(target, "isolated", False) is not True
                or getattr(target, "data_directory", None) != expected_directory):
            raise OperationError("ops.protection.control_plane_config")
        archive_path, size, digest = self._archive_file(verified_artifact)
        receiver = "import base64;exec(base64.b64decode('{}'))".format(
            base64.b64encode(_REMOTE_RECEIVER.encode("utf-8")).decode("ascii"))
        command = ["python3", "-c", receiver,
                   expected_directory, str(size), digest]
        self.ssh.run_stream(
            target, command, archive_path, expected_size=size,
            expected_sha256=digest, timeout=1800,
        )
        return StagedControlPlaneArtifact(
            path=expected_directory + "/incoming/payload.tar", size=size, sha256=digest,
        )
