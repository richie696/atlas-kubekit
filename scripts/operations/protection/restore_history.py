# SPDX-License-Identifier: MIT
"""Private SQLite adapter for append-only K1-V restore outcomes."""
import json
import os
from pathlib import Path
import sqlite3
import stat
from contextlib import closing

from ..models import OperationError
from ..reporting import private_directory
from .restore_outcome import RestoreOutcome, read_outcome, validate_source_key


class SQLiteRestoreOutcomeStore:
    """Persist public restore outcomes on the independent operations manager."""

    def __init__(self, directory):
        self.directory = private_directory(directory)
        self.path = self.directory / "restore-outcomes.sqlite"
        if self.path.is_symlink():
            raise OperationError("ops.error.path")
        if self.path.exists():
            info = self.path.stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077):
                raise OperationError("ops.error.path")
        else:
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            except FileExistsError:
                pass
            except OSError:
                raise OperationError("ops.protection.state_store") from None
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _initialize(self):
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS restore_outcomes ("
                    "cluster_identity TEXT NOT NULL, object_kind TEXT NOT NULL, object_id TEXT NOT NULL, "
                    "restore_request_id TEXT NOT NULL, restore_run_id TEXT NOT NULL, record_json TEXT NOT NULL, "
                    "PRIMARY KEY (cluster_identity, restore_request_id, restore_run_id))"
                )
            os.chmod(self.path, 0o600)
        except (OSError, sqlite3.Error):
            raise OperationError("ops.protection.state_store") from None

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _key(record):
        return (record["clusterIdentity"], record["restoreRequestId"], record["restoreRunId"])

    @staticmethod
    def _immutable_fields():
        return (
            "schemaVersion", "clusterIdentity", "objectKind", "objectId", "namespace",
            "objectName", "policyId", "restoreRequestId", "restoreRunId", "recoveryPointId",
            "targetId", "startedAt",
        )

    @staticmethod
    def _read_indexed_row(row):
        outcome = read_outcome(json.loads(row[3]))
        if (
            (outcome["clusterIdentity"], outcome["objectKind"], outcome["objectId"])
            != tuple(row[:3])
        ):
            raise OperationError("ops.protection.state_store")
        return outcome

    def write(self, raw_outcome: RestoreOutcome) -> bool:
        outcome = read_outcome(raw_outcome)
        key = self._key(outcome)
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT record_json FROM restore_outcomes WHERE cluster_identity=? "
                    "AND restore_request_id=? AND restore_run_id=?", key,
                ).fetchone()
                if existing:
                    previous = read_outcome(json.loads(existing[0]))
                    if previous == outcome:
                        return False
                    if (previous["status"] != "running" or outcome["status"] == "running"
                            or any(previous[field] != outcome[field]
                                   for field in self._immutable_fields())):
                        raise OperationError("ops.protection.request_conflict")
                    connection.execute(
                        "UPDATE restore_outcomes SET record_json=? WHERE cluster_identity=? "
                        "AND restore_request_id=? AND restore_run_id=?",
                        (self._json(outcome), *key),
                    )
                    return False
                connection.execute(
                    "INSERT INTO restore_outcomes VALUES (?, ?, ?, ?, ?, ?)",
                    (outcome["clusterIdentity"], outcome["objectKind"], outcome["objectId"],
                     outcome["restoreRequestId"], outcome["restoreRunId"], self._json(outcome)),
                )
                return True
        except OperationError:
            raise
        except (sqlite3.Error, ValueError, TypeError):
            raise OperationError("ops.protection.state_store") from None

    def list_for_object(self, cluster_identity, object_kind, object_id):
        validate_source_key(cluster_identity, object_kind, object_id)
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT cluster_identity, object_kind, object_id, record_json "
                    "FROM restore_outcomes WHERE cluster_identity=? "
                    "AND object_kind=? AND object_id=? ORDER BY rowid",
                    (cluster_identity, object_kind, object_id),
                ).fetchall()
            return [self._read_indexed_row(row) for row in rows]
        except (sqlite3.Error, ValueError, TypeError):
            raise OperationError("ops.protection.state_store") from None

    def list_all(self):
        """Return validated restore outcomes for reporting and monitoring consumers."""
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT cluster_identity, object_kind, object_id, record_json "
                    "FROM restore_outcomes ORDER BY rowid"
                ).fetchall()
            return tuple(self._read_indexed_row(row) for row in rows)
        except (sqlite3.Error, ValueError, TypeError):
            raise OperationError("ops.protection.state_store") from None
