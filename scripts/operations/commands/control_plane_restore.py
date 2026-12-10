# SPDX-License-Identifier: MIT
"""Official 06 entrypoint for a confirmation-bound isolated C2 restore."""
import json
import os
from pathlib import Path
import stat

from ..models import OperationError
from ..protection.control_plane_restore_request import read_request
from ..protection.control_plane_restore_workflow import confirmation_text
from ..protection.control_plane_restore_target import ControlPlaneRestoreTargetStore
from ..protection.control_plane_source_target import ControlPlaneSourceTargetStore
from ..protection.recovery_catalog import list_recovery_point_previews
from ..protection.reference_store import ProtectedReferenceStore
from ..protection.restore_runtime_factory import create_local_control_plane_restore_workflow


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
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 65536):
            raise OperationError("ops.protection.private_file")

        def unique_pairs(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("duplicate key")
                value[key] = item
            return value

        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            payload = stream.read(65537)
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
    return read_request(request)


def perform(args, tr, *, workflow_factory=create_local_control_plane_restore_workflow):
    request = _read_request(args.control_plane_restore_request_file)
    s3_target_id = args.control_plane_restore_s3_target_id
    if not s3_target_id:
        raise OperationError("ops.protection.invalid")

    evidence_path = getattr(args, "control_plane_source_fence_evidence", None)
    profiles = ProtectedReferenceStore(args.profile_dir)
    source = ControlPlaneSourceTargetStore(args.profile_dir, offline=evidence_path is not None).resolve(
        request["clusterIdentity"])
    target = ControlPlaneRestoreTargetStore(args.profile_dir).resolve(request["restoreTargetId"])
    if source.cluster_identity != request["clusterIdentity"] or not target.isolated:
        raise OperationError("ops.protection.control_plane_config")
    store = profiles.create_for_target(s3_target_id)
    previews = list_recovery_point_previews(
        store, request["clusterIdentity"], object_kind="control-plane",
    )
    preview = next((item for item in previews
                    if item["recoveryPointId"] == request["recoveryPointId"]), None)
    if preview is None:
        raise OperationError("ops.protection.recovery_point_missing")
    if preview["availability"] in ("missing", "unreachable", "size-mismatch"):
        raise OperationError("ops.protection.s3_artifact")
    if (preview["clusterIdentity"] != request["clusterIdentity"]
            or preview["objectKind"] != "control-plane"):
        raise OperationError("ops.protection.recovery_point_missing")

    confirmation = confirmation_text(request)
    payload = {
        "schemaVersion": "control-plane-restore-preview/v1beta1",
        "source": {key: preview[key] for key in (
            "clusterIdentity", "objectId", "namespace", "objectName",
            "recoveryPointId", "dataAt", "availability")},
        "sourceTarget": {"sourceTargetId": source.source_target_id,
                         "host": source.host, "apiVIP": source.api_vip},
        "target": {"restoreTargetId": target.restore_target_id,
                   "host": target.host, "apiVIP": target.api_vip,
                   "isolated": target.isolated},
        "requiredConfirmation": confirmation,
    }
    if evidence_path is not None:
        payload["sourceIsolationMode"] = "signed-physical"
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
    supplied = args.control_plane_restore_confirmation
    if supplied is None:
        if not os.isatty(0):
            raise OperationError("ops.protection.restore_confirmation")
        supplied = input(tr("ops.protection.restore_confirmation_prompt") + "\n> ").strip()
    if supplied != confirmation:
        raise OperationError("ops.protection.restore_confirmation")

    fence_options = {} if evidence_path is None else {"source_fence_evidence": evidence_path}
    workflow = workflow_factory(
        profile_directory=args.profile_dir,
        artifact_directory=args.protection_artifact_dir,
        history_directory=args.protection_history_dir,
        s3_target_id=s3_target_id,
        **fence_options,
    )
    outcome = workflow.execute(request, supplied)
    print(json.dumps({
        "schemaVersion": outcome["schemaVersion"],
        "restoreRequestId": outcome["restoreRequestId"],
        "restoreRunId": outcome["restoreRunId"],
        "recoveryPointId": outcome["recoveryPointId"],
        "restoreTargetId": outcome["targetId"],
        "status": outcome["status"], "errorCode": outcome["errorCode"],
        "checks": outcome["checks"],
    }, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if outcome["status"] == "succeeded" else 1
