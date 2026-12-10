# SPDX-License-Identifier: MIT
"""Durable, monitor-independent policy scheduling state machine (P3)."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Protocol, TypedDict, Literal, Optional

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import private_directory
from .backup_execution import BackupExecution, BackupRequest, read_request
from .policy import BackupPolicy, read_policy, read_stored_policy


class ScheduledBackupExecutor(Protocol):
    def execute(self, policy: BackupPolicy, request_id: str, scheduled_at: str):
        """Execute one immutable policy occurrence through the P2 coordinator."""


class ScheduledRequestFactory(Protocol):
    def build(self, policy: BackupPolicy, request_id: str,
              scheduled_at: str) -> BackupRequest:
        """Resolve configured engine parameters and build a public P2 request."""


class P2ScheduledBackupExecutor:
    """Validate a provider-built request before delegating the occurrence to P2."""

    def __init__(self, coordinator: BackupExecution, requests: ScheduledRequestFactory):
        self.coordinator, self.requests = coordinator, requests

    def execute(self, policy: BackupPolicy, request_id: str, scheduled_at: str):
        request = read_request(self.requests.build(policy, request_id, scheduled_at))
        expected = {
            "clusterIdentity": policy["clusterIdentity"],
            "policyId": policy["policyId"],
            "requestId": request_id,
            "objectKind": policy["objectKind"],
            "objectId": policy["objectId"],
            "namespace": policy["namespace"],
            "objectName": policy["objectName"],
            "targetId": policy["targetId"],
        }
        if any(request[key] != value for key, value in expected.items()):
            raise OperationError("ops.protection.request_conflict")
        return self.coordinator.execute(request)


class PolicyRuntimeScheduledBackupExecutor:
    """Run P3's pinned policy snapshot through the same P4 runtime as U1."""

    def __init__(self, runtime):
        self.runtime = runtime

    def execute(self, policy, request_id, scheduled_at):
        # scheduled_at is retained by P3 for audit and due-time state. It does
        # not alter backup contents or cause the runtime to reread mutable P1.
        return self.runtime.execute_snapshot(
            policy, request_id,
            expected_cluster_identity=policy["clusterIdentity"],
            expected_policy_id=policy["policyId"],
        )


class ScheduleTick(TypedDict):
    policyId: str
    requestId: str
    scheduledAt: str
    state: Literal["published", "retry-pending"]
    errorCode: Optional[str]


def _parse_time(value: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise OperationError("ops.protection.schedule_time")
    try:
        result = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise OperationError("ops.protection.schedule_time") from None
    if result.utcoffset() != timedelta(0):
        raise OperationError("ops.protection.schedule_time")
    return result


def _time_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise OperationError("ops.protection.schedule_time")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _request_id(cluster_identity: str, policy_id: str, scheduled_at: str) -> str:
    digest = hashlib.sha256(
        (cluster_identity + "\0" + policy_id + "\0" + scheduled_at).encode("utf-8")
    ).hexdigest()
    return "scheduled-" + digest


class ScheduleStore:
    """Private schedule state; one pending occurrence is retained until P2 confirms publish."""

    def __init__(self, directory):
        self.directory = private_directory(directory)
        self.path = self.directory / "backup-schedules.sqlite"
        if self.path.is_symlink():
            raise OperationError("ops.protection.state_store")
        if self.path.exists():
            info = self.path.stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077):
                raise OperationError("ops.protection.state_store")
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
                connection.execute("BEGIN IMMEDIATE")
                exists = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='policy_schedules'"
                ).fetchone()
                if not exists:
                    self._create_table(connection, "policy_schedules")
                else:
                    info = connection.execute("PRAGMA table_info(policy_schedules)").fetchall()
                    primary_key = [row[1] for row in sorted((row for row in info if row[5]),
                                                            key=lambda row: row[5])]
                    if primary_key == ["policy_id"]:
                        self._migrate_legacy_table(connection)
                    elif primary_key != ["cluster_identity", "policy_id"]:
                        raise OperationError("ops.protection.state_store")
                connection.commit()
            os.chmod(self.path, 0o600)
        except OperationError:
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            raise OperationError("ops.protection.state_store") from None

    @staticmethod
    def _create_table(connection, name):
        if name not in ("policy_schedules", "policy_schedules_v2"):
            raise OperationError("ops.protection.state_store")
        connection.execute(f"""CREATE TABLE {name} (
                    cluster_identity TEXT NOT NULL,
                    policy_id TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    period_seconds INTEGER NOT NULL,
                    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                    next_due_at TEXT NOT NULL,
                    pending_request_id TEXT,
                    pending_scheduled_at TEXT,
                    pending_policy_json TEXT,
                    PRIMARY KEY(cluster_identity, policy_id),
                    CHECK ((pending_request_id IS NULL AND pending_scheduled_at IS NULL
                            AND pending_policy_json IS NULL) OR
                           (pending_request_id IS NOT NULL AND pending_scheduled_at IS NOT NULL
                            AND pending_policy_json IS NOT NULL))
                )""")

    @classmethod
    def _migrate_legacy_table(cls, connection):
        rows = connection.execute(
            "SELECT policy_id, policy_json, period_seconds, enabled, next_due_at, "
            "pending_request_id, pending_scheduled_at, pending_policy_json FROM policy_schedules"
        ).fetchall()
        migrated = []
        for (policy_id, policy_json, period, enabled, next_due, request_id,
             scheduled_at, pending_json) in rows:
            policy = read_policy(json.loads(policy_json))
            if policy["policyId"] != policy_id or policy["periodSeconds"] != period:
                raise OperationError("ops.protection.state_store")
            if type(enabled) is not int or enabled not in (0, 1):
                raise OperationError("ops.protection.state_store")
            _parse_time(next_due)
            if request_id is not None:
                _parse_time(scheduled_at)
                pending = read_policy(json.loads(pending_json))
                if (pending["policyId"] != policy_id
                        or pending["clusterIdentity"] != policy["clusterIdentity"]):
                    raise OperationError("ops.protection.state_store")
            migrated.append((policy["clusterIdentity"], policy_id, policy_json, period,
                             enabled, next_due, request_id, scheduled_at, pending_json))
        connection.execute("ALTER TABLE policy_schedules RENAME TO policy_schedules_legacy")
        cls._create_table(connection, "policy_schedules")
        connection.executemany(
            "INSERT INTO policy_schedules (cluster_identity, policy_id, policy_json, "
            "period_seconds, enabled, next_due_at, pending_request_id, pending_scheduled_at, "
            "pending_policy_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", migrated,
        )
        connection.execute("DROP TABLE policy_schedules_legacy")

    @staticmethod
    def _json(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def reconcile(self, policies, now: datetime):
        """Create/update/pause per-policy schedules without duplicating schedule rows."""
        now_text = _time_text(now)
        parsed = tuple(read_stored_policy(policy) for policy in policies)
        keys = [(policy["clusterIdentity"], policy["policyId"]) for policy in parsed]
        if len(set(keys)) != len(parsed):
            raise OperationError("ops.protection.invalid")
        active = {key: policy for key, policy in zip(keys, parsed)}
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                for (cluster_identity, policy_id), policy in active.items():
                    row = connection.execute(
                        "SELECT period_seconds, enabled FROM policy_schedules "
                        "WHERE cluster_identity=? AND policy_id=?",
                        (cluster_identity, policy_id),
                    ).fetchone()
                    if row is None:
                        next_due = _time_text(now + timedelta(seconds=policy["periodSeconds"]))
                        connection.execute(
                            "INSERT INTO policy_schedules VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                            (cluster_identity, policy_id, self._json(policy), policy["periodSeconds"],
                             int(policy["enabled"]), next_due),
                        )
                    else:
                        old_period, was_enabled = row
                        changed = old_period != policy["periodSeconds"]
                        reenabled = not was_enabled and policy["enabled"]
                        reset_due = changed or reenabled
                        if reset_due:
                            next_due = _time_text(now + timedelta(seconds=policy["periodSeconds"]))
                            connection.execute(
                                "UPDATE policy_schedules SET policy_json=?, period_seconds=?, enabled=?, "
                                "next_due_at=? WHERE cluster_identity=? AND policy_id=?",
                                (self._json(policy), policy["periodSeconds"], int(policy["enabled"]),
                                 next_due, cluster_identity, policy_id),
                            )
                        else:
                            connection.execute(
                                "UPDATE policy_schedules SET policy_json=?, period_seconds=?, enabled=? "
                                "WHERE cluster_identity=? AND policy_id=?",
                                (self._json(policy), policy["periodSeconds"], int(policy["enabled"]),
                                 cluster_identity, policy_id),
                            )
                configured = set(active)
                existing = connection.execute(
                    "SELECT cluster_identity, policy_id FROM policy_schedules WHERE enabled=1"
                ).fetchall()
                for existing_key in existing:
                    if tuple(existing_key) not in configured:
                        connection.execute(
                            "UPDATE policy_schedules SET enabled=0 "
                            "WHERE cluster_identity=? AND policy_id=?", tuple(existing_key),
                        )
                connection.commit()
        except OperationError:
            raise
        except sqlite3.Error:
            raise OperationError("ops.protection.state_store") from None

    def _claim_due(self, now: datetime):
        now_text = _time_text(now)
        claimed = []
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute(
                    "SELECT cluster_identity, policy_id, policy_json, period_seconds, next_due_at, "
                    "pending_request_id, pending_scheduled_at, pending_policy_json "
                    "FROM policy_schedules WHERE enabled=1 ORDER BY cluster_identity, policy_id"
                ).fetchall()
                for (cluster_identity, policy_id, policy_json, period, next_due_text,
                     pending_id, pending_time, pending_policy_json) in rows:
                    if pending_id is None:
                        next_due = _parse_time(next_due_text)
                        if next_due > now:
                            continue
                        scheduled_at = _time_text(next_due)
                        pending_id = _request_id(cluster_identity, policy_id, scheduled_at)
                        pending_time = scheduled_at
                        pending_policy_json = policy_json
                        missed_slots = int((now - next_due).total_seconds() // period) + 1
                        next_due_text = _time_text(next_due + timedelta(seconds=missed_slots * period))
                        connection.execute(
                            "UPDATE policy_schedules SET next_due_at=?, pending_request_id=?, "
                            "pending_scheduled_at=?, pending_policy_json=? "
                            "WHERE cluster_identity=? AND policy_id=?",
                            (next_due_text, pending_id, pending_time, pending_policy_json,
                             cluster_identity, policy_id),
                        )
                    claimed.append((cluster_identity, policy_id, pending_id, pending_time,
                                    read_stored_policy(json.loads(pending_policy_json))))
                connection.commit()
            return tuple(claimed)
        except (sqlite3.Error, ValueError, TypeError):
            raise OperationError("ops.protection.state_store") from None

    def _complete(self, cluster_identity, policy_id, request_id):
        try:
            with closing(self._connect()) as connection, connection:
                changed = connection.execute(
                    "UPDATE policy_schedules SET pending_request_id=NULL, pending_scheduled_at=NULL, "
                    "pending_policy_json=NULL WHERE cluster_identity=? AND policy_id=? "
                    "AND pending_request_id=?",
                    (cluster_identity, policy_id, request_id),
                ).rowcount
                if changed != 1:
                    raise OperationError("ops.protection.state_store")
        except OperationError:
            raise
        except sqlite3.Error:
            raise OperationError("ops.protection.state_store") from None

    def tick(self, policies, now: datetime, executor: ScheduledBackupExecutor):
        """Reconcile then run due work; retries reuse the same policy snapshot and request ID."""
        with exclusive_lock(self.directory, "backup-scheduler"):
            self.reconcile(policies, now)
            results = []
            for cluster_identity, policy_id, request_id, scheduled_at, policy in self._claim_due(now):
                try:
                    outcome = executor.execute(policy, request_id, scheduled_at)
                    published = isinstance(outcome, dict) and outcome.get("state") == "published"
                    if published:
                        self._complete(cluster_identity, policy_id, request_id)
                    results.append({
                        "clusterIdentity": cluster_identity,
                        "policyId": policy_id,
                        "requestId": request_id,
                        "scheduledAt": scheduled_at,
                        "state": "published" if published else "retry-pending",
                        "errorCode": None if published else "execution-unconfirmed",
                    })
                except Exception:
                    results.append({
                        "clusterIdentity": cluster_identity,
                        "policyId": policy_id,
                        "requestId": request_id,
                        "scheduledAt": scheduled_at,
                        "state": "retry-pending",
                        "errorCode": "execution-failed",
                    })
            return tuple(results)

    def rows(self):
        try:
            with closing(self._connect()) as connection:
                rows = connection.execute(
                    "SELECT cluster_identity, policy_id, enabled, period_seconds, next_due_at, "
                    "pending_request_id, pending_scheduled_at FROM policy_schedules "
                    "ORDER BY cluster_identity, policy_id"
                ).fetchall()
            return tuple({
                "clusterIdentity": row[0], "policyId": row[1], "enabled": bool(row[2]),
                "periodSeconds": row[3], "nextDueAt": row[4],
                "pendingRequestId": row[5], "pendingScheduledAt": row[6],
            } for row in rows)
        except sqlite3.Error:
            raise OperationError("ops.protection.state_store") from None
