# SPDX-License-Identifier: MIT
"""Run bounded remote scripts only after verifying a registered SSH host key."""
import base64
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager

from ..models import OperationError


_HOST = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|(?:[0-9]{1,3}\.){3}[0-9]{1,3})")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}\$?")
_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_MAX_SCRIPT_BYTES = 2 * 1024 * 1024
_MAX_OUTPUT_BYTES = 1024 * 1024
_MAX_STREAM_BYTES = 4 * 1024**3


def _target_values(target):
    try:
        host = target.host
        user = target.ssh_user
        port = target.ssh_port
        fingerprint = target.host_key_fingerprint
        identity = Path(target.ssh_identity_file).expanduser().absolute()
        isolated = getattr(target, "isolated", False)
        read_only_source = getattr(target, "read_only_source", False)
    except (AttributeError, TypeError, ValueError):
        raise OperationError("ops.protection.control_plane_config") from None
    if (not isinstance(host, str) or not _HOST.fullmatch(host)
            or not isinstance(user, str) or not _USER.fullmatch(user)
            or type(port) is not int or not 1 <= port <= 65535
            or not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint)
            or (isolated is not True and read_only_source is not True)):
        raise OperationError("ops.protection.control_plane_config")
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ipaddress.IPv4Address(host)
        except ipaddress.AddressValueError:
            raise OperationError("ops.protection.control_plane_config") from None
    try:
        if any(parent.is_symlink() for parent in (identity, *identity.parents)):
            raise OperationError("ops.protection.private_file")
        info = identity.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size < 1):
            raise OperationError("ops.protection.private_file")
    except FileNotFoundError:
        raise OperationError("ops.protection.reference_missing") from None
    except OSError:
        raise OperationError("ops.protection.private_file") from None
    return host, user, port, fingerprint, identity


def _keyscan_entry(line):
    parts = line.split()
    if len(parts) < 3 or parts[1] != "ssh-ed25519":
        return None
    key = parts[2]
    try:
        raw = base64.b64decode(key, validate=True)
    except (ValueError, base64.binascii.Error):
        return None
    digest = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")
    return key, "SHA256:" + digest


class PinnedSSH:
    """Verify a registered SHA256 pin, then send a fixed `sudo bash -s` script over SSH."""

    def __init__(self, *, runner=subprocess.run, temporary_directory=tempfile.TemporaryDirectory,
                 keyscan_binary=None, process_factory=subprocess.Popen):
        self.runner = runner
        self.temporary_directory = temporary_directory
        self.keyscan_binary = keyscan_binary or shutil.which("ssh-keyscan")
        self.process_factory = process_factory

    @contextmanager
    def _pinned_command(self, target, remote_command, timeout):
        host, user, port, expected, identity = _target_values(target)
        if (not isinstance(remote_command, str) or not remote_command
                or any(ord(char) < 32 for char in remote_command)
                or len(remote_command.encode("utf-8")) > _MAX_SCRIPT_BYTES
                or type(timeout) not in (int, float) or not 1 <= timeout <= 1800):
            raise OperationError("ops.protection.control_plane_config")
        if not self.keyscan_binary:
            raise OperationError("ops.error.tool", "ssh-keyscan")

        try:
            scan = self.runner(
                [self.keyscan_binary, "-T", "5", "-p", str(port), "-t", "ed25519", host],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise OperationError("ops.error.target") from None
        if scan.returncode != 0 or not isinstance(scan.stdout, bytes):
            raise OperationError("ops.error.target")
        entries = {_keyscan_entry(line.decode("ascii", "ignore")) for line in scan.stdout.splitlines()}
        entries.discard(None)
        if len(entries) != 1 or next(iter(entries))[1] != expected:
            raise OperationError("ops.protection.control_plane_config")
        key, _fingerprint = next(iter(entries))

        try:
            with self.temporary_directory(prefix="atlas-ssh-pin-") as directory:
                pin_directory = Path(directory)
                os.chmod(pin_directory, 0o700)
                known_hosts = pin_directory / "known_hosts"
                host_token = host if port == 22 else f"[{host}]:{port}"
                descriptor = os.open(known_hosts, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                    stream.write(f"{host_token} ssh-ed25519 {key}\n")
                args = [
                    "ssh", "-F", "/dev/null", "-p", str(port),
                    "-o", "BatchMode=yes",
                    "-o", "IdentitiesOnly=yes",
                    "-o", "StrictHostKeyChecking=yes",
                    "-o", "UpdateHostKeys=no",
                    "-o", "CheckHostIP=no",
                    "-o", "VerifyHostKeyDNS=no",
                    "-o", "GlobalKnownHostsFile=/dev/null",
                    "-o", f"UserKnownHostsFile={known_hosts}",
                    "-o", "ConnectTimeout=8",
                    "-o", "ServerAliveInterval=5",
                    "-o", "ServerAliveCountMax=2",
                    "-i", str(identity), f"{user}@{host}", remote_command,
                ]
                yield args
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.error.target") from None

    def run_script(self, target, script, *, timeout=120):
        if not isinstance(script, bytes) or not script or len(script) > _MAX_SCRIPT_BYTES:
            raise OperationError("ops.protection.control_plane_config")
        with self._pinned_command(target, "sudo -n bash -s", timeout) as args:
            try:
                result = self.runner(
                    args, input=script, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=timeout, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise OperationError("ops.error.target") from None
            if result.returncode != 0:
                raise OperationError("ops.error.target")
            if not isinstance(result.stdout, bytes) or len(result.stdout) > _MAX_OUTPUT_BYTES:
                raise OperationError("ops.error.target")
            return result.stdout

    @staticmethod
    def _stream_source(source):
        try:
            path = Path(source).expanduser().absolute()
            if any(parent.is_symlink() for parent in (path, *path.parents)):
                raise OperationError("ops.protection.private_file")
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077
                    or not 1 <= info.st_size <= _MAX_STREAM_BYTES):
                os.close(descriptor)
                raise OperationError("ops.protection.private_file")
            return os.fdopen(descriptor, "rb"), info.st_size
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.private_file") from None

    def run_stream(self, target, command, source, *, expected_size, expected_sha256,
                   timeout=1800):
        """Stream a private file as stdin to a fixed, caller-owned root command.

        This exists for large verified restore artifacts: SSH host pinning is the
        same as run_script, but the file is never loaded into memory or argv.
        Remote command construction belongs to the C2 adapter, not user input.
        """
        if (not isinstance(command, (list, tuple)) or not command
                or len(command) > 16
                or any(not isinstance(item, str) or not item or "\x00" in item
                       or any(ord(char) < 32 for char in item) for item in command)
                or type(expected_size) is not int or not 1 <= expected_size <= _MAX_STREAM_BYTES
                or not isinstance(expected_sha256, str)
                or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)):
            raise OperationError("ops.protection.control_plane_config")
        remote_command = "sudo -n -- " + shlex.join(command)
        stream, size = self._stream_source(source)
        if size != expected_size:
            stream.close()
            raise OperationError("ops.protection.integrity")
        try:
            with stream, self._pinned_command(target, remote_command, timeout) as args:
                process = None
                digest = hashlib.sha256()
                try:
                    process = self.process_factory(
                        args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    while True:
                        block = stream.read(1024 * 1024)
                        if not block:
                            break
                        digest.update(block)
                        process.stdin.write(block)
                    process.stdin.close()
                    result = process.wait(timeout=timeout)
                except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
                    if process is not None and process.poll() is None:
                        process.kill()
                        process.wait()
                    # The remote receiver may have created a partial stage file.
                    raise OperationError("ops.protection.restore_result_unknown") from None
                if result != 0:
                    # A lost/failed SSH response cannot prove the target did not
                    # finish an atomic stage immediately before disconnecting.
                    raise OperationError("ops.protection.restore_result_unknown")
                if digest.hexdigest() != expected_sha256:
                    raise OperationError("ops.protection.integrity")
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.restore_result_unknown") from None
