# SPDX-License-Identifier: MIT
"""K1-P publication and discovery over the S3 object-store port."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

from ..models import OperationError
from .backup_run import read_run
from .coordination import recovery_read_lock
from .object_store import ObjectStore, ObjectStoreError
from .schema import identifier
from .recovery_point import compare_request, read_manifest
from .identity import utc_timestamp


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _storage_failure(error):
    if error.code == "clock-skew":
        return OperationError("ops.protection.s3_clock_skew")
    if error.code == "credential-rejected":
        return OperationError("ops.protection.s3_credentials")
    if error.code == "not-found":
        return OperationError("ops.protection.s3_artifact_missing")
    if error.code == "response-too-large":
        return OperationError("ops.protection.s3_response_too_large")
    return OperationError("ops.protection.s3_unavailable")


def _artifact_key(manifest):
    artifact = manifest["artifact"]
    if "fileName" not in artifact:
        raise OperationError("ops.protection.s3_artifact")
    return "/".join((manifest["clusterIdentity"], manifest["policyId"],
                     manifest["recoveryPointId"], manifest["runId"], artifact["fileName"]))


def _verify_uploaded_file(store: ObjectStore, key, expected_size, expected_sha):
    try:
        info = store.head(key)
        if info.size != expected_size:
            raise OperationError("ops.protection.integrity")
        with tempfile.TemporaryDirectory(prefix="atlas-s3-verify-") as directory:
            downloaded = Path(directory) / "artifact"
            store.get_to_file(key, downloaded, max_bytes=expected_size)
            digest = hashlib.sha256()
            size = 0
            with downloaded.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
            if size != expected_size or digest.hexdigest() != expected_sha:
                raise OperationError("ops.protection.integrity")
    except ObjectStoreError as exc:
        raise _storage_failure(exc) from None


def _read_marker(store, key):
    try:
        payload = store.get(key)
    except ObjectStoreError as exc:
        if exc.status == 404:
            return None
        raise _storage_failure(exc) from None
    try:
        if len(payload) > 128 * 1024:
            raise ValueError()
        value = json.loads(payload.decode("utf-8"))
        return read_manifest(value)
    except (UnicodeError, ValueError, TypeError):
        raise OperationError("ops.protection.invalid") from None


def publish_file_recovery_point(store: ObjectStore, manifest, attempt, artifact_path):
    """Upload an encrypted file, verify its stored bytes, then conditionally publish its marker."""
    try:
        point = read_manifest(manifest)
        run = read_run(attempt)
    except OperationError:
        raise
    if point["objectKind"] == "persistentvolumeclaim":
        raise OperationError("ops.protection.s3_artifact")
    if run["status"] not in ("running", "publication-unknown"):
        raise OperationError("ops.protection.request_conflict")
    if point["targetId"] != store.target_id:
        raise OperationError("ops.protection.s3_target")
    marker_key = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
    existing = _read_marker(store, marker_key)
    if existing is not None:
        comparison = compare_request(existing, run, point["targetId"], point["parametersSha256"])
        if comparison == "replay":
            return "replay", existing
        if comparison == "different-request":
            raise OperationError("ops.protection.s3_marker_conflict")
        raise OperationError("ops.protection.request_conflict")
    if point["runId"] != run["runId"]:
        raise OperationError("ops.protection.request_conflict")
    if any(point[key] != run[key] for key in (
        "clusterIdentity", "policyId", "objectKind", "namespace", "objectName", "objectId"
    )):
        raise OperationError("ops.protection.request_conflict")
    path = Path(artifact_path)
    if path.name != point["artifact"]["fileName"] or not path.is_file() or path.is_symlink():
        raise OperationError("ops.protection.s3_artifact")
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
    except OSError:
        raise OperationError("ops.protection.s3_artifact") from None
    if size != point["artifact"]["size"] or digest.hexdigest() != point["artifact"]["sha256"]:
        raise OperationError("ops.protection.integrity")

    artifact_key = _artifact_key(point)
    try:
        try:
            store.put_file(artifact_key, path, if_absent=True)
        except ObjectStoreError as exc:
            if exc.code != "precondition-failed":
                raise
        _verify_uploaded_file(store, artifact_key, size, digest.hexdigest())

        try:
            store.put_bytes(marker_key, _json_bytes(point), if_absent=True)
            return "published", point
        except ObjectStoreError as exc:
            if exc.code != "precondition-failed":
                if exc.status == 0 or exc.status >= 500:
                    raise OperationError("ops.protection.publication_unknown") from None
                raise
        existing = _read_marker(store, marker_key)
        if existing is None:
            raise OperationError("ops.protection.publication_unknown")
        comparison = compare_request(existing, run, point["targetId"], point["parametersSha256"])
        if comparison == "replay":
            return "replay", existing
        if comparison == "different-request":
            raise OperationError("ops.protection.s3_marker_conflict")
        raise OperationError("ops.protection.request_conflict")
    except ObjectStoreError as exc:
        raise _storage_failure(exc) from None


def publish_native_recovery_point(store: ObjectStore, manifest, attempt):
    """Publish a completion marker for an external Longhorn-native PVC backup."""
    point = read_manifest(manifest)
    run = read_run(attempt)
    if (point["objectKind"] != "persistentvolumeclaim"
            or "backupId" not in point["artifact"]):
        raise OperationError("ops.protection.s3_artifact")
    if run["status"] not in ("running", "publication-unknown"):
        raise OperationError("ops.protection.request_conflict")
    if point["targetId"] != store.target_id:
        raise OperationError("ops.protection.s3_target")
    if point["runId"] != run["runId"] or any(point[key] != run[key] for key in (
        "clusterIdentity", "policyId", "objectKind", "namespace", "objectName", "objectId"
    )):
        raise OperationError("ops.protection.request_conflict")

    marker_key = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
    existing = _read_marker(store, marker_key)
    if existing is not None:
        comparison = compare_request(existing, run, point["targetId"], point["parametersSha256"])
        if comparison == "replay":
            return "replay", existing
        if comparison == "different-request":
            raise OperationError("ops.protection.s3_marker_conflict")
        raise OperationError("ops.protection.request_conflict")
    try:
        store.put_bytes(marker_key, _json_bytes(point), if_absent=True)
        return "published", point
    except ObjectStoreError as exc:
        if exc.code != "precondition-failed":
            if exc.status == 0 or exc.status >= 500:
                raise OperationError("ops.protection.publication_unknown") from None
            raise _storage_failure(exc) from None
    existing = _read_marker(store, marker_key)
    if existing is None:
        raise OperationError("ops.protection.publication_unknown")
    comparison = compare_request(existing, run, point["targetId"], point["parametersSha256"])
    if comparison == "replay":
        return "replay", existing
    if comparison == "different-request":
        raise OperationError("ops.protection.s3_marker_conflict")
    raise OperationError("ops.protection.request_conflict")


def discover_recovery_points(store: ObjectStore, cluster_identity):
    """List only structurally valid completion markers for the requested source cluster."""
    identifier(cluster_identity, uid=True)
    prefix = f"requests/{cluster_identity}/"
    markers, token = [], None
    seen_tokens = set()
    try:
        while True:
            page, token = store.list(prefix, token)
            markers.extend(item.key for item in page if item.key.endswith(".json"))
            if token is None:
                break
            if token in seen_tokens:
                raise OperationError("ops.protection.invalid")
            seen_tokens.add(token)
        points = []
        for key in markers:
            point = _read_marker(store, key)
            if point is None:
                continue
            if point["clusterIdentity"] != cluster_identity or key != (
                f"requests/{cluster_identity}/{point['requestId']}.json"
            ):
                raise OperationError("ops.protection.invalid")
            if point["targetId"] != store.target_id:
                raise OperationError("ops.protection.invalid")
            if "fileName" in point["artifact"]:
                _artifact_key(point)
            points.append(point)
        return tuple(sorted(points, key=lambda item: (
            utc_timestamp(item["dataAt"]), utc_timestamp(item["completedAt"]),
            item["recoveryPointId"]
        )))
    except ObjectStoreError as exc:
        raise _storage_failure(exc) from None


def select_recovery_point(points, object_kind, object_name, namespace=None,
                          object_id=None, at_or_before=None):
    """Select the newest data snapshot matching the requested source identity and time bound."""
    bound = utc_timestamp(at_or_before) if at_or_before is not None else None
    candidates = []
    for raw in points:
        point = read_manifest(raw)
        if (point["objectKind"] != object_kind or point["objectName"] != object_name
                or point["namespace"] != namespace
                or (object_id is not None and point["objectId"] != object_id)):
            continue
        data_at = utc_timestamp(point["dataAt"])
        if bound is None or data_at <= bound:
            candidates.append(point)
    if not candidates:
        raise OperationError("ops.protection.recovery_point_missing")
    return max(candidates, key=lambda point: (
        utc_timestamp(point["dataAt"]), utc_timestamp(point["completedAt"]), point["recoveryPointId"]
    ))


def retrieve_file_recovery_point(store: ObjectStore, recovery_point, destination):
    """Read a published encrypted file into a private non-overwriting path after digest verification."""
    point = read_manifest(recovery_point)
    if "fileName" not in point["artifact"] or point["targetId"] != store.target_id:
        raise OperationError("ops.protection.s3_artifact")
    with recovery_read_lock(store.target_id):
        marker_key = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
        published = _read_marker(store, marker_key)
        if published != point:
            raise OperationError("ops.protection.recovery_point_missing")

        target = Path(destination)
        try:
            parent_real = target.parent.resolve(strict=True)
            target = parent_real / target.name
            if (not target.name or target.name in (".", "..") or not parent_real.is_dir()
                    or parent_real.stat().st_uid != os.geteuid() or parent_real.stat().st_mode & 0o077
                    or target.exists() or target.is_symlink()):
                raise OperationError("ops.protection.private_file")
            fd, temporary = tempfile.mkstemp(prefix=".atlas-recovery-", dir=parent_real)
            os.fchmod(fd, 0o600)
            os.close(fd)
            os.unlink(temporary)
        except OperationError:
            raise
        except OSError:
            raise OperationError("ops.protection.private_file") from None

        try:
            key = _artifact_key(point)
            store.get_to_file(key, temporary, max_bytes=point["artifact"]["size"])
            digest = hashlib.sha256()
            size = 0
            with open(temporary, "rb") as artifact:
                while chunk := artifact.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
            if size != point["artifact"]["size"] or digest.hexdigest() != point["artifact"]["sha256"]:
                raise OperationError("ops.protection.integrity")
            os.link(temporary, target)
            return point, target
        except ObjectStoreError as exc:
            raise _storage_failure(exc) from None
        except FileExistsError:
            raise OperationError("ops.protection.private_file") from None
        except OSError:
            raise OperationError("ops.protection.private_file") from None
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
