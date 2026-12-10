# SPDX-License-Identifier: MIT
"""Preview and resume policy-scoped S3 recovery-point retention cleanup."""
from contextlib import closing
import json
import os
from pathlib import Path
import stat
from typing import Protocol

from ..models import OperationError
from ..reporting import atomic_json, private_directory
from .coordination import retention_write_lock
from .identity import public_id, utc_timestamp
from .object_store import ObjectDeleter, ObjectStore, ObjectStoreError
from .recovery_point import read_manifest
from .schema import identifier
from .s3_recovery_points import (
    _artifact_key,
    _read_marker,
    _storage_failure,
    _verify_uploaded_file,
    discover_recovery_points,
)


_PLAN_VERSION = "s3-retention-plan/v1beta1"
_JOURNAL_VERSION = "s3-retention-journal/v1beta1"
_MAX_JOURNAL_BYTES = 4 * 1024 * 1024


class RetentionStore(ObjectStore, ObjectDeleter, Protocol):
    """K1-P read/write port plus the optional deletion capability for cleanup."""


def _pages(store, prefix):
    keys, token, seen = [], None, set()
    try:
        while True:
            page, token = store.list(prefix, token)
            keys.extend(row.key for row in page)
            if token is None:
                return tuple(keys)
            if token in seen:
                raise OperationError("ops.protection.invalid")
            seen.add(token)
    except ObjectStoreError as exc:
        raise _storage_failure(exc) from None


def _all_markers(store):
    """Read every published marker in the target bucket to detect shared artifacts."""
    points = []
    for key in _pages(store, "requests/"):
        if not key.endswith(".json"):
            continue
        point = _read_marker(store, key)
        if point is None:
            continue
        if (point["targetId"] != store.target_id
                or key != f"requests/{point['clusterIdentity']}/{point['requestId']}.json"):
            raise OperationError("ops.protection.invalid")
        points.append((key, point))
    return tuple(points)


def preview_policy_retention(store: RetentionStore, cluster_identity, policy_id, retention_count):
    """Plan deletions while preserving the newest N verified points per exact source identity."""
    identifier(cluster_identity, uid=True)
    public_id(policy_id)
    if type(retention_count) is not int or not 1 <= retention_count <= 1000:
        raise OperationError("ops.protection.invalid")

    points = [point for point in discover_recovery_points(store, cluster_identity)
              if point["policyId"] == policy_id and point["objectKind"] != "persistentvolumeclaim"]
    groups = {}
    for point in points:
        source = (point["objectKind"], point["objectId"], point["namespace"], point["objectName"])
        groups.setdefault(source, []).append(point)

    protected, candidates = [], []
    insufficient_verified_points = False
    for source_points in groups.values():
        ordered = sorted(source_points, key=lambda point: (
            utc_timestamp(point["dataAt"]), utc_timestamp(point["completedAt"]),
            point["recoveryPointId"]
        ), reverse=True)
        verified = []
        for point in ordered:
            key = _artifact_key(point)
            try:
                _verify_uploaded_file(store, key, point["artifact"]["size"],
                                      point["artifact"]["sha256"])
            except OperationError as exc:
                if exc.key not in ("ops.protection.integrity", "ops.protection.s3_artifact_missing"):
                    raise
                continue
            verified.append(point)
        # Never prune a group unless N complete, byte-verified restore points remain.
        if len(verified) < retention_count:
            insufficient_verified_points = True
            protected.extend(point["recoveryPointId"] for point in verified)
            continue
        kept_ids = {point["recoveryPointId"] for point in verified[:retention_count]}
        protected.extend(kept_ids)
        candidates.extend(point for point in source_points
                          if point["recoveryPointId"] not in kept_ids
                          and point in verified)

    markers = _all_markers(store) if candidates else ()
    references = {}
    for marker_key, point in markers:
        if "fileName" in point["artifact"]:
            references.setdefault(_artifact_key(point), set()).add(marker_key)

    actions = []
    for point in sorted(candidates, key=lambda value: (
        value["clusterIdentity"], value["policyId"], value["objectId"],
        utc_timestamp(value["dataAt"]), value["recoveryPointId"]
    )):
        marker_key = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
        artifact_key = _artifact_key(point)
        owners = references.get(artifact_key, set())
        actions.append({
            "manifest": point,
            "markerKey": marker_key,
            "artifactKey": artifact_key,
            "deleteArtifact": owners == {marker_key},
            "phase": "planned",
        })

    return {
        "schemaVersion": _PLAN_VERSION,
        "targetId": store.target_id,
        "clusterIdentity": cluster_identity,
        "policyId": policy_id,
        "retentionCount": retention_count,
        "protectedRecoveryPointIds": sorted(set(protected)),
        "insufficientVerifiedPoints": insufficient_verified_points,
        "actions": actions,
    }


def _validate_plan(plan, target_id):
    if (not isinstance(plan, dict) or plan.get("schemaVersion") != _PLAN_VERSION
            or plan.get("targetId") != target_id):
        raise OperationError("ops.protection.invalid")
    identifier(plan.get("clusterIdentity"), uid=True)
    public_id(plan.get("policyId"))
    count = plan.get("retentionCount")
    if type(count) is not int or not 1 <= count <= 1000:
        raise OperationError("ops.protection.invalid")
    protected = plan.get("protectedRecoveryPointIds")
    actions = plan.get("actions")
    insufficient = plan.get("insufficientVerifiedPoints")
    if (not isinstance(protected, list) or not isinstance(actions, list)
            or type(insufficient) is not bool
            or len(actions) > 100000):
        raise OperationError("ops.protection.invalid")
    for point_id in protected:
        public_id(point_id)
    for action in actions:
        if not isinstance(action, dict) or action.keys() != {
            "manifest", "markerKey", "artifactKey", "deleteArtifact", "phase"
        }:
            raise OperationError("ops.protection.invalid")
        point = read_manifest(action["manifest"])
        expected_marker = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
        if (point["clusterIdentity"] != plan["clusterIdentity"]
                or point["policyId"] != plan["policyId"]
                or point["objectKind"] == "persistentvolumeclaim"
                or action["markerKey"] != expected_marker
                or action["artifactKey"] != _artifact_key(point)
                or type(action["deleteArtifact"]) is not bool
                or action["phase"] not in ("planned", "marker-deleted", "complete")):
            raise OperationError("ops.protection.invalid")
    return plan


def _read_private_json(path):
    path = Path(path)
    if path.is_symlink():
        raise OperationError("ops.protection.private_file")
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > _MAX_JOURNAL_BYTES):
            raise OperationError("ops.protection.private_file")
        with closing(os.fdopen(fd, "rb")) as stream:
            fd = -1
            raw = stream.read(_MAX_JOURNAL_BYTES + 1)
        if len(raw) > _MAX_JOURNAL_BYTES:
            raise OperationError("ops.protection.private_file")
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except OperationError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError):
        raise OperationError("ops.protection.private_file") from None
    finally:
        if fd >= 0:
            os.close(fd)


def _write_journal(path, plan):
    plan = dict(plan)
    plan["schemaVersion"] = _JOURNAL_VERSION
    atomic_json(path, plan)


def _journal_plan(journal, target_id):
    if journal.get("schemaVersion") != _JOURNAL_VERSION:
        raise OperationError("ops.protection.invalid")
    plan = dict(journal)
    plan["schemaVersion"] = _PLAN_VERSION
    return _validate_plan(plan, target_id)


def _assert_protected_points(store, plan):
    if not plan["protectedRecoveryPointIds"]:
        return
    current = discover_recovery_points(store, plan["clusterIdentity"])
    by_id = {point["recoveryPointId"]: point for point in current}
    for point_id in plan["protectedRecoveryPointIds"]:
        point = by_id.get(point_id)
        if point is None or point["policyId"] != plan["policyId"]:
            raise OperationError("ops.protection.request_conflict")
        _verify_uploaded_file(store, _artifact_key(point), point["artifact"]["size"],
                              point["artifact"]["sha256"])


def _has_other_reference(store, action):
    for marker_key, point in _all_markers(store):
        if marker_key != action["markerKey"] and "fileName" in point["artifact"]:
            if _artifact_key(point) == action["artifactKey"]:
                return True
    return False


def execute_policy_retention(store: RetentionStore, plan, journal_path):
    """Apply a reviewed plan and persist phases so interruption can safely resume."""
    plan = _validate_plan(plan, store.target_id)
    path = Path(journal_path).expanduser().absolute()
    directory = private_directory(path.parent)
    if path.name in ("", ".", ".."):
        raise OperationError("ops.protection.private_file")

    with retention_write_lock(store.target_id):
        if path.exists() or path.is_symlink():
            journal = _read_private_json(path)
            active = _journal_plan(journal, store.target_id)
            if any(active[key] != plan[key] for key in (
                "clusterIdentity", "policyId", "retentionCount"
            )):
                raise OperationError("ops.protection.request_conflict")
            plan = active
        else:
            current = preview_policy_retention(
                store, plan["clusterIdentity"], plan["policyId"], plan["retentionCount"]
            )
            if current != plan:
                completed = (current["protectedRecoveryPointIds"]
                             == plan["protectedRecoveryPointIds"]
                             and not current["actions"])
                if completed:
                    for action in plan["actions"]:
                        if _read_marker(store, action["markerKey"]) is not None:
                            completed = False
                            break
                if completed:
                    return {
                        "deletedRecoveryPointIds": [],
                        "retainedRecoveryPointIds": plan["protectedRecoveryPointIds"],
                        "sharedArtifactsPreserved": [],
                        "insufficientVerifiedPoints": plan["insufficientVerifiedPoints"],
                        "alreadyCompleted": True,
                    }
                raise OperationError("ops.protection.request_conflict")
            if not plan["actions"]:
                return {
                    "deletedRecoveryPointIds": [],
                    "retainedRecoveryPointIds": plan["protectedRecoveryPointIds"],
                    "sharedArtifactsPreserved": [],
                    "insufficientVerifiedPoints": plan["insufficientVerifiedPoints"],
                    "alreadyCompleted": False,
                }
            _assert_protected_points(store, plan)
            _write_journal(path, plan)

        _assert_protected_points(store, plan)
        shared_preserved = set()
        try:
            for action in plan["actions"]:
                if action["phase"] == "complete":
                    continue
                marker = _read_marker(store, action["markerKey"])
                if marker is not None and marker != action["manifest"]:
                    raise OperationError("ops.protection.request_conflict")
                try:
                    if marker is not None:
                        store.delete(action["markerKey"])
                except ObjectStoreError as exc:
                    raise _storage_failure(exc) from None
                action["phase"] = "marker-deleted"
                _write_journal(path, plan)

                if action["deleteArtifact"]:
                    if _has_other_reference(store, action):
                        shared_preserved.add(action["artifactKey"])
                    else:
                        try:
                            store.delete(action["artifactKey"])
                        except ObjectStoreError as exc:
                            raise _storage_failure(exc) from None
                else:
                    shared_preserved.add(action["artifactKey"])
                action["phase"] = "complete"
                _write_journal(path, plan)
        except (OperationError, OSError):
            raise

        path.unlink(missing_ok=True)
        return {
            "deletedRecoveryPointIds": [action["manifest"]["recoveryPointId"]
                                         for action in plan["actions"]],
            "retainedRecoveryPointIds": plan["protectedRecoveryPointIds"],
            "sharedArtifactsPreserved": sorted(shared_preserved),
            "insufficientVerifiedPoints": plan["insufficientVerifiedPoints"],
            "alreadyCompleted": False,
        }
