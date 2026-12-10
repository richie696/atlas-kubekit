# SPDX-License-Identifier: MIT
"""D2 restore an encrypted PostgreSQL custom archive into a new database only."""
from pathlib import Path
import os
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Protocol

from ..models import OperationError
from ..reporting import private_directory
from .age_archive import verify as verify_ciphertext
from .identity import public_id
from .postgresql_backup import PostgreSQLLogin, PostgreSQLCredentialResolver, _tls_ca_fingerprint
from .recovery_point import RecoveryPointManifest, read_manifest
from .postgresql_version import normalize_server_version, postgres_major


class AgeIdentityResolver(Protocol):
    def resolve(self, recovery_key_ref: str) -> Path:
        """Return an owned, private age identity file for this exact key version."""


class PostgreSQLRestoreEngine:
    """D2 adapter that refuses existing target databases and never auto-drops data."""

    def __init__(self, host, port, credential_ref, credentials: PostgreSQLCredentialResolver,
                 identities: AgeIdentityResolver, temporary_directory, tls_ca_path=None):
        if (not isinstance(host, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}[A-Za-z0-9]|[A-Za-z0-9]", host)
                or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(credential_ref, str) or not re.fullmatch(
                    r"secret://[a-z0-9.-]+/[A-Za-z0-9._-]+@v[1-9][0-9]*", credential_ref)):
            raise OperationError("ops.protection.postgresql_config")
        try:
            _tls_ca_fingerprint(tls_ca_path)
        except OperationError:
            raise OperationError("ops.protection.postgresql_config") from None
        self.host, self.port, self.credential_ref = host, port, credential_ref
        self.tls_ca_path = tls_ca_path
        self.credentials, self.identities = credentials, identities
        self.directory = private_directory(temporary_directory)

    @staticmethod
    def _identity_file(value):
        identity = Path(value).expanduser().absolute()
        try:
            if any(parent.is_symlink() for parent in (identity, *identity.parents)):
                raise OperationError("ops.protection.private_file")
            fd = os.open(identity, os.O_RDONLY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            os.close(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or not 1 <= info.st_size <= 64 * 1024):
                raise OperationError("ops.protection.private_file")
            return identity
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.private_file") from None

    @staticmethod
    def _run(args, env, *, stdout=subprocess.DEVNULL, timeout=1800):
        try:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=stdout,
                                    stderr=subprocess.DEVNULL, env=env, timeout=timeout,
                                    check=False)
        except (OSError, subprocess.SubprocessError):
            raise OperationError("ops.protection.postgresql_tool") from None
        if result.returncode:
            raise OperationError("ops.protection.postgresql_restore")
        return result

    @staticmethod
    def _capture(args, env, *, timeout=30):
        try:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=env, timeout=timeout,
                                    check=False)
        except (OSError, subprocess.SubprocessError):
            raise OperationError("ops.protection.postgresql_tool") from None
        if result.returncode:
            raise OperationError("ops.protection.postgresql_target")
        return result.stdout.decode("utf-8", errors="replace").strip()

    def _pg_environment(self, passfile):
        env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
        env.update(PGPASSFILE=str(passfile), PGSSLMODE="verify-full")
        if self.tls_ca_path is not None:
            env["PGSSLROOTCERT"] = self.tls_ca_path
        return env

    def restore(self, raw_manifest: RecoveryPointManifest, artifact_path, target_database: str):
        point = read_manifest(raw_manifest)
        if point["objectKind"] != "postgresql" or "fileName" not in point["artifact"]:
            raise OperationError("ops.protection.invalid")
        public_id(target_database)
        artifact = Path(artifact_path).expanduser().absolute()
        if artifact.name != point["artifact"]["fileName"]:
            raise OperationError("ops.protection.s3_artifact")
        verify_ciphertext({"path": str(artifact), "size": point["artifact"]["size"],
                           "sha256": point["artifact"]["sha256"]})
        try:
            login = self.credentials.resolve(self.credential_ref)
        except Exception:
            raise OperationError("ops.protection.postgresql_credentials") from None
        if (not isinstance(login, PostgreSQLLogin) or not login.username or not login.password
                or any(c in login.username for c in ":\x00\r\n")):
            raise OperationError("ops.protection.postgresql_credentials")
        try:
            identity = self._identity_file(self.identities.resolve(
                point["artifact"]["recoveryKeyRef"]))
        except OperationError:
            raise
        except Exception:
            raise OperationError("ops.protection.postgresql_credentials") from None
        age, pg_restore, psql, createdb = [] , [], [], []
        for name, result in (("age", age), ("pg_restore", pg_restore),
                             ("psql", psql), ("createdb", createdb)):
            path = shutil.which(name)
            if not path:
                raise OperationError("ops.protection.postgresql_tool")
            result.append(path)
        source_version = re.match(r"server([0-9]+(?:-[0-9]+)*)-dump", point["engineVersion"])
        if not source_version:
            raise OperationError("ops.protection.invalid")
        source_major = postgres_major(source_version.group(1).replace("-", "."))

        with tempfile.TemporaryDirectory(prefix="atlas-pg-restore-", dir=self.directory) as temp:
            os.chmod(temp, 0o700)
            temporary = Path(temp)
            passfile = temporary / ".pgpass"
            plaintext = temporary / "database.dump"
            fields = (self.host, str(self.port), "*", login.username, login.password)
            if any(not isinstance(value, str) or any(c in value for c in "\x00\r\n")
                   for value in fields):
                raise OperationError("ops.protection.postgresql_credentials")
            line = ":".join(value.replace("\\", "\\\\").replace(":", "\\:")
                             for value in fields) + "\n"
            descriptor = os.open(passfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                output.write(line)
                output.flush()
                os.fsync(output.fileno())
            env = self._pg_environment(passfile)
            fd = os.open(plaintext, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as output:
                try:
                    self._run([age[0], "--decrypt", "--identity", str(identity), str(artifact)],
                              env, stdout=output)
                except OperationError:
                    raise OperationError("ops.protection.recovery_key_rejected") from None
                output.flush()
                os.fsync(output.fileno())
            if plaintext.stat().st_size == 0:
                raise OperationError("ops.protection.integrity")
            # Validate archive readability and versions before any target mutation.
            try:
                self._run([pg_restore[0], "--list", str(plaintext)], env)
            except OperationError:
                raise OperationError("ops.protection.postgresql_archive") from None
            restore_version = self._capture([pg_restore[0], "--version"], env)
            restore_match = re.search(r"([0-9]+(?:\.[0-9]+){0,2})", restore_version)
            target_version = self._capture([
                psql[0], "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
                "--host", self.host, "--port", str(self.port), "--username", login.username,
                "--dbname", "postgres", "--command", "SHOW server_version",
            ], env)
            try:
                normalized_target_version = normalize_server_version(target_version)
            except OperationError:
                raise OperationError("ops.protection.postgresql_version") from None
            if (not restore_match
                    or postgres_major(restore_match.group(1)) != source_major
                    or postgres_major(normalized_target_version) != source_major):
                raise OperationError("ops.protection.postgresql_version")
            presence_sql = ("SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_database WHERE datname = '"
                            + target_database + "') THEN 'present' ELSE 'absent' END")
            presence = self._capture([
                psql[0], "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
                "--host", self.host, "--port", str(self.port), "--username", login.username,
                "--dbname", "postgres", "--command", presence_sql,
            ], env)
            if presence != "absent":
                raise OperationError("ops.protection.postgresql_target_conflict")
            try:
                self._run([createdb[0], "--no-password", "--host", self.host, "--port",
                           str(self.port), "--username", login.username, "--owner", login.username,
                           "--template", "template0", "--encoding", "UTF8", target_database], env)
            except OperationError as error:
                # Close the check/create race without ever deleting or modifying the colliding DB.
                after = self._capture([
                    psql[0], "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
                    "--host", self.host, "--port", str(self.port), "--username", login.username,
                    "--dbname", "postgres", "--command", presence_sql,
                ], env)
                if after == "present":
                    raise OperationError("ops.protection.postgresql_target_conflict") from None
                raise error
            self._run([pg_restore[0], "--no-password", "--exit-on-error", "--no-owner",
                       "--no-privileges", "--host", self.host, "--port", str(self.port),
                       "--username", login.username, "--dbname", target_database,
                       str(plaintext)], env)
            try:
                readable = self._capture([
                    psql[0], "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
                    "--host", self.host, "--port", str(self.port), "--username", login.username,
                    "--dbname", target_database, "--command", "SELECT 1",
                ], env)
            except OperationError:
                # Import already completed; a lost readback cannot prove the final target state.
                raise OperationError("ops.protection.restore_result_unknown") from None
            if readable != "1":
                raise OperationError("ops.protection.restore_result_unknown")
            return {"state": "restored", "targetDatabase": target_database,
                    "serverVersion": target_version, "recoveryPointId": point["recoveryPointId"]}
