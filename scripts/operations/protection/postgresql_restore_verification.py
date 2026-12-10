# SPDX-License-Identifier: MIT
"""Immutable, target-bound PostgreSQL restore evidence rules and verifier."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from shutil import which as _which_executable
import subprocess
import tempfile
import uuid

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import atomic_json, private_directory
from .identity import public_id


_SCHEMA = "postgresql-restore-verification/v1"
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_CHECK_ID = "database-record-match"
_CONSTRAINT_CHECK_ID = "database-constraints-preserved"
_WRITE_CHECK_ID = "database-write"


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise OperationError("ops.protection.reference_invalid")
    return value


def _qualified(schema, table):
    return '"{}"."{}"'.format(_identifier(schema), _identifier(table))


def _scalar(value):
    return value is None or type(value) in (str, int, bool)


def _validate_rules(target_id, rules):
    public_id(target_id)
    if not isinstance(rules, dict) or set(rules) != {
            "schemaVersion", "restoreTargetId", "knownRows", "constraints", "writeProbe"}:
        raise OperationError("ops.protection.reference_invalid")
    if rules["schemaVersion"] != _SCHEMA or rules["restoreTargetId"] != target_id:
        raise OperationError("ops.protection.reference_invalid")
    rows, constraints, probe = rules["knownRows"], rules["constraints"], rules["writeProbe"]
    if (not isinstance(rows, list) or not 1 <= len(rows) <= 50
            or not isinstance(constraints, list) or not 1 <= len(constraints) <= 50
            or not isinstance(probe, dict)
            or set(probe) != {"schema", "table", "keyColumn", "valueColumn", "valuePrefix"}):
        raise OperationError("ops.protection.reference_invalid")
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"schema", "table", "match", "expected"}
                or not isinstance(row["match"], dict) or not row["match"]
                or not isinstance(row["expected"], dict) or not row["expected"]):
            raise OperationError("ops.protection.reference_invalid")
        _qualified(row["schema"], row["table"])
        for mapping in (row["match"], row["expected"]):
            if (len(mapping) > 32 or any(not _IDENTIFIER.fullmatch(key) for key in mapping)
                    or any(not _scalar(value) for value in mapping.values())):
                raise OperationError("ops.protection.reference_invalid")
        if any(key in row["match"] and row["match"][key] != value
               for key, value in row["expected"].items()):
            raise OperationError("ops.protection.reference_invalid")
    for item in constraints:
        if (not isinstance(item, dict) or set(item) != {"schema", "table", "name"}
                or not isinstance(item["name"], str) or not _IDENTIFIER.fullmatch(item["name"])
                or len(item["name"]) > 63):
            raise OperationError("ops.protection.reference_invalid")
        _qualified(item["schema"], item["table"])
    _qualified(probe["schema"], probe["table"])
    _identifier(probe["keyColumn"])
    _identifier(probe["valueColumn"])
    if ((probe["schema"], probe["table"], probe["keyColumn"], probe["valueColumn"])
            != ("atlas_kubekit", "restore_verification_probe", "probe_id", "probe_value")):
        raise OperationError("ops.protection.reference_invalid")
    if (probe["keyColumn"] == probe["valueColumn"]
            or not isinstance(probe["valuePrefix"], str)
            or not 1 <= len(probe["valuePrefix"]) <= 96
            or any(ord(c) < 32 for c in probe["valuePrefix"])):
        raise OperationError("ops.protection.reference_invalid")
    return rules


def _sql_literal(value):
    if value is None:
        return "NULL"
    if type(value) is bool:
        return "TRUE" if value else "FALSE"
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return "'{}'".format(value.replace("'", "''"))
    raise OperationError("ops.protection.reference_invalid")


def _where(mapping):
    return " AND ".join('"{}" IS NOT DISTINCT FROM {}'.format(
        _identifier(key), _sql_literal(value)) for key, value in sorted(mapping.items()))


class PostgreSQLRestoreVerificationStore:
    """Private immutable verification policies indexed by the registered restore target ID."""

    def __init__(self, directory):
        self.directory = private_directory(Path(directory).expanduser().absolute()
                                            / "postgresql-restore-verification")

    def _path(self, target_id):
        return self.directory / (hashlib.sha256(target_id.encode("utf-8")).hexdigest() + ".json")

    def save(self, target_id, rules):
        rules = _validate_rules(target_id, rules)
        path = self._path(target_id)
        lock = "pg-restore-verify-" + hashlib.sha256(target_id.encode("utf-8")).hexdigest()[:40]
        with exclusive_lock(self.directory, lock):
            if path.exists() or path.is_symlink():
                if self.resolve(target_id) != rules:
                    raise OperationError("ops.protection.reference_conflict")
                return path
            atomic_json(path, rules)
        return path

    def resolve(self, target_id):
        public_id(target_id)
        path = self._path(target_id)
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
                rules = json.loads(stream.read(65537).decode("utf-8"))
        except FileNotFoundError:
            raise OperationError("ops.protection.reference_missing") from None
        except OperationError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError):
            raise OperationError("ops.protection.reference_invalid") from None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return _validate_rules(target_id, rules)

    @staticmethod
    def read_registration_file(path, target_id):
        """Read an owner-only JSON rule file without following symlinks."""
        if not isinstance(path, str) or not path:
            raise OperationError("ops.protection.reference_invalid")
        file = Path(path).expanduser().absolute()
        if any(parent.is_symlink() for parent in (file, *file.parents)):
            raise OperationError("ops.protection.private_file")
        descriptor = -1
        try:
            descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 65536):
                raise OperationError("ops.protection.private_file")
            with closing(os.fdopen(descriptor, "rb")) as stream:
                descriptor = -1
                rules = json.loads(stream.read(65537).decode("utf-8"))
        except FileNotFoundError:
            raise OperationError("ops.protection.reference_missing") from None
        except OperationError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError):
            raise OperationError("ops.protection.reference_invalid") from None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return _validate_rules(target_id, rules)


@dataclass(frozen=True)
class PostgreSQLRestoreTargetVerifier:
    """Execute only registered identifier/value checks through isolated psql sessions."""

    target: object
    credentials: object
    rules: dict
    runner: object = subprocess.run

    def _psql(self, database, sql):
        from .postgresql_backup import PostgreSQLLogin

        try:
            login = self.credentials.resolve(self.target.credential_ref)
        except Exception:
            raise OperationError("ops.protection.postgresql_credentials") from None
        if not isinstance(login, PostgreSQLLogin) or not login.username or not login.password:
            raise OperationError("ops.protection.postgresql_credentials")
        if any(c in value for value in (self.target.host, login.username, login.password)
               for c in "\x00\r\n"):
            raise OperationError("ops.protection.postgresql_credentials")
        psql = _which_executable("psql")
        if not psql:
            raise OperationError("ops.protection.postgresql_tool")
        with tempfile.TemporaryDirectory(prefix="atlas-pg-verify-") as folder:
            os.chmod(folder, 0o700)
            passfile = Path(folder) / ".pgpass"
            fields = (self.target.host, str(self.target.port), database,
                      login.username, login.password)
            line = ":".join(value.replace("\\", "\\\\").replace(":", "\\:")
                             for value in fields) + "\n"
            descriptor = os.open(passfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                output.write(line)
            env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
            env.update(PGPASSFILE=str(passfile), PGSSLMODE="verify-full")
            if self.target.tls_ca_path:
                env["PGSSLROOTCERT"] = self.target.tls_ca_path
            try:
                result = self.runner(
                    [psql, "--no-psqlrc", "--no-password", "--set", "ON_ERROR_STOP=1",
                     "--tuples-only", "--no-align",
                     "--quiet", "--host", self.target.host, "--port", str(self.target.port),
                     "--username", login.username, "--dbname", database, "--file", "-"],
                    input=sql, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, env=env, timeout=30, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                raise OperationError("ops.protection.postgresql_tool") from None
            if result.returncode:
                raise OperationError("ops.protection.postgresql_target")
            return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def verify(self, result, manifest, target_database):
        rules = _validate_rules(self.target.restore_target_id, self.rules)
        row_checks = []
        for index, rule in enumerate(rules["knownRows"]):
            expected = dict(rule["match"])
            expected.update(rule["expected"])
            query = "SELECT count(*) FROM {} WHERE {};".format(
                _qualified(rule["schema"], rule["table"]), _where(expected))
            output = self._psql(target_database, query)
            if output != ["1"]:
                raise OperationError("ops.protection.postgresql_verification")
            row_checks.append(index)

        for rule in rules["constraints"]:
            query = ("SELECT count(*) FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid "
                     "JOIN pg_namespace n ON n.oid=t.relnamespace WHERE n.nspname={} "
                     "AND t.relname={} AND c.conname={} AND c.convalidated IS TRUE "
                     "AND c.contype IN ('p','u','c','f');").format(
                         _sql_literal(rule["schema"]), _sql_literal(rule["table"]),
                         _sql_literal(rule["name"]))
            if self._psql(target_database, query) != ["1"]:
                raise OperationError("ops.protection.postgresql_verification")

        probe = rules["writeProbe"]
        probe_key = "restore-probe-" + uuid.uuid4().hex
        probe_value = probe["valuePrefix"] + "-" + uuid.uuid4().hex
        table = _qualified(probe["schema"], probe["table"])
        key_col, value_col = _identifier(probe["keyColumn"]), _identifier(probe["valueColumn"])
        insert = "INSERT INTO {} (\"{}\", \"{}\") VALUES ({}, {}); COMMIT;".format(
            table, key_col, value_col, _sql_literal(probe_key), _sql_literal(probe_value))
        if self._psql(target_database, "BEGIN; " + insert) != []:
            raise OperationError("ops.protection.postgresql_verification")
        readback = "SELECT count(*) FROM {} WHERE \"{}\"={} AND \"{}\"={};".format(
            table, key_col, _sql_literal(probe_key), value_col, _sql_literal(probe_value))
        if self._psql(target_database, readback) != ["1"]:
            raise OperationError("ops.protection.postgresql_verification")
        return [
            {"checkId": _CHECK_ID, "status": "passed", "evidenceId": "registered-known-rows-{}".format(len(row_checks))},
            {"checkId": _CONSTRAINT_CHECK_ID, "status": "passed", "evidenceId": "registered-constraints-{}".format(len(rules["constraints"]))},
            {"checkId": _WRITE_CHECK_ID, "status": "passed", "evidenceId": "committed-write-readback"},
        ]
