# SPDX-License-Identifier: MIT
"""Official 06 entrypoint for a confirmed Longhorn restore to a new PVC."""
import json
import os
from pathlib import Path
import stat

from ..models import OperationError
from ..protection.longhorn_restore_request import read_restore_request
from ..protection.longhorn_restore_workflow import confirmation_text
from ..protection.longhorn_restore_target import LonghornRestoreClusterRegistry
from ..protection.longhorn_restore_verification import LonghornRestoreVerificationStore
from ..protection.recovery_catalog import list_recovery_point_previews
from ..protection.reference_store import ProtectedReferenceStore
from ..protection.restore_runtime_factory import create_local_longhorn_restore_workflow


def _read_request(path):
    if not isinstance(path, str) or not path:
        raise OperationError("ops.protection.invalid")
    file = Path(path).expanduser().absolute()
    if any(parent.is_symlink() for parent in (file, *file.parents)):
        raise OperationError("ops.protection.private_file")
    descriptor = -1
    try:
        descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            raise OperationError("ops.protection.reference_invalid")
        with os.fdopen(descriptor, "rb") as source:
            descriptor = -1
            payload = source.read(65537)
        def unique_pairs(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("duplicate key")
                value[key] = item
            return value
        request = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_pairs)
    except FileNotFoundError:
        raise OperationError("ops.protection.reference_missing") from None
    except OperationError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError):
        raise OperationError("ops.protection.reference_invalid") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return read_restore_request(request)


def perform(args, tr, *, workflow_factory=create_local_longhorn_restore_workflow):
    request = _read_request(args.longhorn_restore_request_file)
    s3_target_id = args.longhorn_restore_s3_target_id
    if not s3_target_id or s3_target_id != request.catalog_target_id:
        raise OperationError("ops.protection.invalid")
    profiles = ProtectedReferenceStore(args.profile_dir)
    target = LonghornRestoreClusterRegistry(profiles).resolve(request.restore_target_id)
    LonghornRestoreVerificationStore(args.profile_dir).resolve(
        request.restore_target_id, request.recovery_point_id)
    store = profiles.create_for_target(s3_target_id)
    previews = list_recovery_point_previews(
        store, request.cluster_identity, object_kind="persistentvolumeclaim")
    preview = next((item for item in previews
                    if item["recoveryPointId"] == request.recovery_point_id), None)
    if preview is None:
        raise OperationError("ops.protection.recovery_point_missing")
    if preview["availability"] in ("missing", "unreachable", "size-mismatch"):
        raise OperationError("ops.protection.s3_artifact")
    raw_request = {
        "schemaVersion": "longhorn-pvc-restore-request/v1beta1",
        "clusterIdentity": request.cluster_identity,
        "recoveryPointId": request.recovery_point_id,
        "restoreRequestId": request.restore_request_id,
        "catalogTargetId": request.catalog_target_id,
        "restoreTargetId": request.restore_target_id,
        "targetNamespace": request.target_namespace,
        "targetPvcName": request.target_pvc_name,
        "storageClassName": request.storage_class_name,
        "replicaCount": request.replica_count,
        "isolated": True,
    }
    confirmation = confirmation_text(raw_request)
    print(json.dumps({
        "schemaVersion": "longhorn-pvc-restore-preview/v1beta1",
        "source": {key: preview[key] for key in (
            "clusterIdentity", "objectId", "namespace", "objectName",
            "recoveryPointId", "dataAt", "availability")},
        "target": {"restoreTargetId": target["restoreTargetId"],
                   "clusterIdentity": target["clusterIdentity"],
                   "namespace": request.target_namespace,
                   "pvc": request.target_pvc_name, "isolated": True},
        "requiredConfirmation": confirmation,
    }, ensure_ascii=False, sort_keys=True, indent=2))
    supplied = args.longhorn_restore_confirmation
    if supplied is None:
        if not os.isatty(0):
            raise OperationError("ops.protection.restore_confirmation")
        supplied = input(tr("ops.protection.restore_confirmation_prompt") + "\n> ").strip()
    if supplied != confirmation:
        raise OperationError("ops.protection.restore_confirmation")
    workflow = workflow_factory(
        profile_directory=args.profile_dir,
        history_directory=args.protection_history_dir,
        kubeconfig=args.kubeconfig,
        control_target=args.control_target,
        ssh_identity=args.ssh_identity,
        ssh_config=args.ssh_config,
    )
    outcome = workflow.execute(raw_request, supplied)
    print(json.dumps({
        "schemaVersion": outcome["schemaVersion"],
        "restoreRequestId": outcome["restoreRequestId"],
        "restoreRunId": outcome["restoreRunId"],
        "recoveryPointId": outcome["recoveryPointId"],
        "restoreTargetId": outcome["targetId"],
        "status": outcome["status"],
        "errorCode": outcome["errorCode"],
        "checks": outcome["checks"],
    }, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if outcome["status"] == "succeeded" else 1
