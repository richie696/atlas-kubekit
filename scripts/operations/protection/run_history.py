# SPDX-License-Identifier: MIT
"""Private SQLite history for P2 backup request bindings and K1-R attempts."""
import json
import os
from pathlib import Path
import sqlite3
import stat
from contextlib import closing

from ..models import OperationError, fingerprint
from ..reporting import private_directory
from .backup_run import read_run


class RunHistory:
    """Persist public request fingerprints and append-only attempt identities."""

    def __init__(self, directory):
        self.directory = private_directory(directory)
        self.path = self.directory / "backup-runs.sqlite"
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
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS backup_requests (
                        cluster_identity TEXT NOT NULL,
                        request_id TEXT NOT NULL,
                        request_fingerprint TEXT NOT NULL,
                        request_json TEXT NOT NULL,
                        PRIMARY KEY (cluster_identity, request_id)
                    );
                    CREATE TABLE IF NOT EXISTS backup_attempts (
                        cluster_identity TEXT NOT NULL,
                        request_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        record_json TEXT NOT NULL,
                        PRIMARY KEY (cluster_identity, request_id, run_id),
                        FOREIGN KEY (cluster_identity, request_id)
                          REFERENCES backup_requests(cluster_identity, request_id)
                    );
                """)
            os.chmod(self.path, 0o600)
        except (OSError, sqlite3.Error):
            raise OperationError("ops.protection.state_store") from None

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def bind(self, request):
        key = (request["clusterIdentity"], request["requestId"])
        raw = self._json(request)
        digest = fingerprint(request)
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute(
                    "SELECT request_fingerprint FROM backup_requests "
                    "WHERE cluster_identity=? AND request_id=?", key
                ).fetchone()
                if row and row[0] != digest:
                    raise OperationError("ops.protection.request_conflict")
                connection.execute(
                    "INSERT OR IGNORE INTO backup_requests VALUES (?, ?, ?, ?)",
                    (*key, digest, raw),
                )
        except OperationError:
            raise
        except sqlite3.Error:
            raise OperationError("ops.protection.state_store") from None

    def attempts(self, cluster_identity, request_id):
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT record_json FROM backup_attempts "
                    "WHERE cluster_identity=? AND request_id=? ORDER BY rowid",
                    (cluster_identity, request_id),
                ).fetchall()
            return tuple(read_run(json.loads(row[0])) for row in rows)
        except (sqlite3.Error, ValueError, TypeError):
            raise OperationError("ops.protection.state_store") from None

    def list_all(self):
        """Return validated attempts for read-only reporting and monitoring consumers."""
        try:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT record_json FROM backup_attempts ORDER BY rowid"
                ).fetchall()
            return tuple(read_run(json.loads(row[0])) for row in rows)
        except (sqlite3.Error, ValueError, TypeError):
            raise OperationError("ops.protection.state_store") from None

    def write_attempt(self, record):
        record = read_run(record)
        key = (record["clusterIdentity"], record["requestId"], record["runId"])
        try:
            with closing(self._connect()) as connection, connection:
                existing = connection.execute(
                    "SELECT record_json FROM backup_attempts "
                    "WHERE cluster_identity=? AND request_id=? AND run_id=?", key
                ).fetchone()
                if existing:
                    previous = read_run(json.loads(existing[0]))
                    if previous["status"] != "running" or record["status"] == "running":
                        raise OperationError("ops.protection.request_conflict")
                    if any(previous[field] != record[field] for field in (
                        "clusterIdentity", "policyId", "requestId", "runId", "objectKind",
                        "objectId", "namespace", "objectName", "startedAt"
                    )):
                        raise OperationError("ops.protection.request_conflict")
                    connection.execute(
                        "UPDATE backup_attempts SET record_json=? WHERE cluster_identity=? "
                        "AND request_id=? AND run_id=?", (self._json(record), *key),
                    )
                else:
                    connection.execute(
                        "INSERT INTO backup_attempts VALUES (?, ?, ?, ?)",
                        (*key, self._json(record)),
                    )
        except OperationError:
            raise
        except sqlite3.Error:
            raise OperationError("ops.protection.state_store") from None
