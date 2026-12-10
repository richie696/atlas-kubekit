# SPDX-License-Identifier: MIT
"""D1 PostgreSQL custom-format export encrypted to age before publication."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess
import tempfile
from typing import Optional, Protocol
import uuid

from ..models import OperationError, fingerprint
from ..reporting import private_directory
from .identity import public_id, recovery_key_reference
from .recovery_point import RecoveryPointManifest, read_manifest
from .postgresql_version import normalize_server_version, postgres_major


FORMAT_VERSION = "pg-custom-age-v1"
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}[A-Za-z0-9]|[A-Za-z0-9]")
_AGE_RECIPIENT = re.compile(r"age1[0-9a-z]{50,60}")


@dataclass(frozen=True)
class PostgreSQLLogin:
    username: str
    password: str = field(repr=False)

    def __repr__(self):
        return "PostgreSQLLogin(<redacted>)"


class PostgreSQLCredentialResolver(Protocol):
    def resolve(self, credential_ref: str) -> PostgreSQLLogin:
        """Resolve one immutable secret:// reference without logging its value."""


class AgeRecipientResolver(Protocol):
    def resolve(self, recovery_key_ref: str) -> str:
        """Resolve a versioned public age recipient; private identities are not accepted."""


@dataclass(frozen=True)
class PostgreSQLSource:
    host: str
    port: int
    credential_ref: str
    recovery_key_ref: str
    tls_ca_path: Optional[str] = None


def parameters_sha256(database: str, source: PostgreSQLSource) -> str:
    """Fingerprint only public, output-affecting values; never resolve secret material here."""
    _validate_source(database, source)
    return fingerprint({
        "database": database,
        "host": source.host,
        "port": source.port,
        "credentialRef": source.credential_ref,
        "recoveryKeyRef": source.recovery_key_ref,
        "tlsCAFingerprint": _tls_ca_fingerprint(source.tls_ca_path),
        "format": FORMAT_VERSION,
        "options": ["no-owner", "no-privileges"],
    })


def _validate_source(database, source):
    public_id(database)
    if (not isinstance(source, PostgreSQLSource)
            or not isinstance(source.host, str) or not _HOST.fullmatch(source.host)
            or type(source.port) is not int or not 1 <= source.port <= 65535):
        raise OperationError("ops.protection.postgresql_config")
    if (not isinstance(source.credential_ref, str) or not re.fullmatch(
            r"secret://[a-z0-9.-]+/[A-Za-z0-9._-]+@v[1-9][0-9]*",
            source.credential_ref)):
        raise OperationError("ops.protection.postgresql_config")
    recovery_key_reference(source.recovery_key_ref)


def _tls_ca_fingerprint(path):
    if path is None:
        return "system-trust"
    if not isinstance(path, str) or not os.path.isabs(path):
        raise OperationError("ops.protection.postgresql_config")
    try:
        resolved = Path(path)
        descriptor = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o022
                    or not 1 <= info.st_size <= 1024 * 1024):
                raise OperationError("ops.protection.postgresql_config")
            payload = stream.read(1024 * 1024 + 1)
            if len(payload) != info.st_size:
                raise OperationError("ops.protection.postgresql_config")
        ssl.create_default_context(cafile=str(resolved))
    except OperationError:
        raise
    except (OSError, ssl.SSLError, ValueError):
        raise OperationError("ops.protection.postgresql_config") from None
    return hashlib.sha256(payload).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _safe_tool(name):
    path = shutil.which(name)
    if not path:
        raise OperationError("ops.protection.postgresql_tool")
    return path


def _capture(args, env, *, timeout=30):
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env, timeout=timeout,
                                check=False)
    except (OSError, subprocess.SubprocessError):
        raise OperationError("ops.protection.postgresql_tool") from None
    if result.returncode:
        raise OperationError("ops.protection.postgresql_source")
    return result.stdout.decode("utf-8", errors="replace").strip()


def _pgpass_field(value):
    if not isinstance(value, str) or not value or any(c in value for c in "\x00\r\n"):
        raise OperationError("ops.protection.postgresql_credentials")
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _pg_environment(passfile, tls_ca_path=None):
    # Do not let inherited libpq knobs silently redirect the backup or override auth.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(PGPASSFILE=str(passfile), PGSSLMODE="verify-full")
    if tls_ca_path is not None:
        env["PGSSLROOTCERT"] = tls_ca_path
    return env


def _engine_version(server_version, dump_version, age_version):
    return ("server" + server_version.replace(".", "-") + "-dump"
            + dump_version.replace(".", "-") + "-age" + age_version.replace(".", "-"))


def _write_private(path, payload):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())


def _digest_file(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(descriptor, "rb") as source:
        before = os.fstat(source.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
                or stat.S_IMODE(before.st_mode) & 0o077):
            raise OperationError("ops.protection.private_file")
        header = source.read(22)
        if header != b"age-encryption.org/v1\n":
            raise OperationError("ops.protection.ciphertext")
        digest.update(header)
        size = len(header)
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
        after = os.fstat(source.fileno())
        if (before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns
                or size != after.st_size):
            raise OperationError("ops.error.integrity")
    return size, digest.hexdigest()


class PostgreSQLBackupEngine:
    """P2 engine adapter. It never exposes subprocess output or resolved secrets."""

    def __init__(self, source: PostgreSQLSource, artifact_directory,
                 credentials: PostgreSQLCredentialResolver, recipients: AgeRecipientResolver):
        self.source = source
        self.directory = private_directory(artifact_directory)
        self.credentials = credentials
        self.recipients = recipients

    def engine_version(self, database):
        """Return the exact runtime version string required in the immutable P2 request."""
        _validate_source(database, self.source)
        try:
            login = self.credentials.resolve(self.source.credential_ref)
        except Exception:
            raise OperationError("ops.protection.postgresql_credentials") from None
        if (not isinstance(login, PostgreSQLLogin) or not login.username or not login.password
                or any(c in login.username for c in ":\x00\r\n")):
            raise OperationError("ops.protection.postgresql_credentials")
        pg_dump, psql, age = (_safe_tool("pg_dump"), _safe_tool("psql"), _safe_tool("age"))
        with tempfile.TemporaryDirectory(prefix="atlas-pg-inspect-", dir=self.directory) as temp:
            os.chmod(temp, 0o700)
            passfile = Path(temp) / ".pgpass"
            _write_private(passfile, ("%s:%s:%s:%s:%s\n" % (
                _pgpass_field(self.source.host), self.source.port,
                _pgpass_field(database), _pgpass_field(login.username),
                _pgpass_field(login.password))).encode("utf-8"))
            env = _pg_environment(passfile, self.source.tls_ca_path)
            dump_output = _capture([pg_dump, "--version"], env)
            dump_match = re.search(r"([0-9]+(?:\.[0-9]+){1,2})", dump_output)
            age_output = _capture([age, "--version"], env)
            age_match = re.search(r"([0-9]+(?:\.[0-9]+){1,2})", age_output)
            server = _capture([
                psql, "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
                "--host", self.source.host, "--port", str(self.source.port), "--username",
                login.username, "--dbname", database, "--command", "SHOW server_version",
            ], env)
            if not dump_match or not age_match:
                raise OperationError("ops.protection.postgresql_tool")
            server_version = normalize_server_version(server)
            if postgres_major(dump_match.group(1)) != postgres_major(server_version):
                raise OperationError("ops.protection.postgresql_version")
            return _engine_version(server_version, dump_match.group(1), age_match.group(1))

    def execute(self, request, run_id):
        database = request["objectName"]
        expected = parameters_sha256(database, self.source)
        if request["parametersSha256"] != expected:
            raise OperationError("ops.protection.request_conflict")
        try:
            login = self.credentials.resolve(self.source.credential_ref)
        except Exception:
            raise OperationError("ops.protection.postgresql_credentials") from None
        if (not isinstance(login, PostgreSQLLogin) or not login.username
                or any(c in login.username for c in ":\x00\r\n") or not login.password):
            raise OperationError("ops.protection.postgresql_credentials")
        try:
            recipient = self.recipients.resolve(self.source.recovery_key_ref)
        except Exception:
            raise OperationError("ops.protection.postgresql_config") from None
        if not isinstance(recipient, str) or not _AGE_RECIPIENT.fullmatch(recipient):
            raise OperationError("ops.protection.postgresql_config")
        pg_dump, psql, age = (_safe_tool("pg_dump"), _safe_tool("psql"), _safe_tool("age"))

        # Bind the run path to a validated run ID and create it without following links.
        public_id(run_id)
        run_dir = self.directory / run_id
        data_at = _now()
        try:
            run_dir.mkdir(mode=0o700)
            os.chmod(run_dir, 0o700)
        except OSError:
            raise OperationError("ops.protection.private_file") from None
        plain = run_dir / "database.dump"
        encrypted = run_dir / "database.dump.age"
        passfile = run_dir / ".pgpass"
        password_file_exists = False
        artifact_ok = False
        try:
            _write_private(passfile, ("%s:%s:%s:%s:%s\n" % (
                _pgpass_field(self.source.host), self.source.port,
                _pgpass_field(database), _pgpass_field(login.username),
                _pgpass_field(login.password))).encode("utf-8"))
            password_file_exists = True
            env = _pg_environment(passfile, self.source.tls_ca_path)
            version_output = _capture([pg_dump, "--version"], env)
            pg_dump_version = re.search(r"([0-9]+(?:\.[0-9]+){1,2})", version_output)
            if not pg_dump_version:
                raise OperationError("ops.protection.postgresql_tool")
            age_output = _capture([age, "--version"], env)
            age_version = re.search(r"([0-9]+(?:\.[0-9]+){1,2})", age_output)
            if not age_version:
                raise OperationError("ops.protection.postgresql_tool")
            server_version = _capture([
                psql, "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
                "--host", self.source.host, "--port", str(self.source.port), "--username",
                login.username, "--dbname", database, "--command", "SHOW server_version",
            ], env)
            normalized_server_version = normalize_server_version(server_version)
            if postgres_major(pg_dump_version.group(1)) != postgres_major(normalized_server_version):
                raise OperationError("ops.protection.postgresql_version")
            detected_engine_version = _engine_version(
                normalized_server_version, pg_dump_version.group(1), age_version.group(1))
            if request["engineVersion"] != detected_engine_version:
                raise OperationError("ops.protection.request_conflict")
            _write_private(plain, b"")
            dump_args = [pg_dump, "--no-password", "--format=custom", "--no-owner",
                         "--no-privileges", "--host", self.source.host, "--port",
                         str(self.source.port), "--username", login.username, "--dbname",
                         database, "--file", str(plain)]
            try:
                dumped = subprocess.run(dump_args, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        env=env, timeout=3600, check=False)
            except (OSError, subprocess.SubprocessError):
                raise OperationError("ops.protection.postgresql_source") from None
            if dumped.returncode or plain.stat().st_size <= 0:
                raise OperationError("ops.protection.postgresql_source")
            with plain.open("rb") as stream:
                os.fsync(stream.fileno())
            encrypted_fd = os.open(encrypted, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(encrypted_fd, "wb") as output:
                try:
                    encrypted_result = subprocess.run(
                        [age, "--recipient", recipient, str(plain)], stdin=subprocess.DEVNULL,
                        stdout=output, stderr=subprocess.DEVNULL, env=env, timeout=3600, check=False)
                except (OSError, subprocess.SubprocessError):
                    raise OperationError("ops.protection.postgresql_encryption") from None
                output.flush()
                os.fsync(output.fileno())
            if encrypted_result.returncode:
                raise OperationError("ops.protection.postgresql_encryption")
            size, sha256 = _digest_file(encrypted)
            completed_at = _now()
            point_id = "rp-" + uuid.uuid4().hex
            manifest = read_manifest({
                "schemaVersion": "recovery-point/v1beta1",
                "recoveryPointId": point_id,
                "clusterIdentity": request["clusterIdentity"],
                "objectKind": "postgresql",
                "namespace": None,
                "objectName": database,
                "objectId": request["objectId"],
                "policyId": request["policyId"],
                "requestId": request["requestId"],
                "runId": run_id,
                "targetId": request["targetId"],
                "parametersSha256": expected,
                "engineVersion": detected_engine_version,
                "formatVersion": FORMAT_VERSION,
                "dataAt": data_at,
                "completedAt": completed_at,
                "artifact": {"fileName": encrypted.name, "size": size, "sha256": sha256,
                             "encryption": "age", "recoveryKeyRef": self.source.recovery_key_ref},
            })
            artifact_ok = True
            return manifest, encrypted
        except OperationError:
            raise
        except (OSError, ValueError, TypeError):
            raise OperationError("ops.protection.private_file") from None
        finally:
            if password_file_exists:
                passfile.unlink(missing_ok=True)
            plain.unlink(missing_ok=True)
            if not artifact_ok:
                encrypted.unlink(missing_ok=True)
                try:
                    run_dir.rmdir()
                except OSError:
                    pass
