# SPDX-License-Identifier: MIT
"""Read-only operator command for U2 recovery-point selection and preflight."""
import json
import os

from ..models import OperationError
from ..protection.recovery_catalog import fetch_recovery_point, list_recovery_point_previews
from ..protection.s3_store import S3Config, S3Store


def perform(args, tr):
    if not args.recovery_cluster_identity:
        raise OperationError("ops.protection.invalid")
    store = S3Store(S3Config.from_env(os.environ))
    if args.action == "recovery-point-fetch":
        if not args.recovery_point_id or not args.recovery_destination:
            raise OperationError("ops.protection.invalid")
        point, path = fetch_recovery_point(
            store, args.recovery_cluster_identity, args.recovery_point_id,
            args.recovery_destination,
        )
        print(json.dumps({
            "schemaVersion": "recovery-point-fetch/v1beta1",
            "clusterIdentity": point["clusterIdentity"],
            "recoveryPointId": point["recoveryPointId"],
            "artifactFileName": point["artifact"]["fileName"],
            "sha256": point["artifact"]["sha256"],
            "verifiedPath": str(path),
            "integrity": "sha256-and-size-verified",
        }, ensure_ascii=False, sort_keys=True, indent=2))
        return 0
    if args.action != "recovery-points-list":
        raise OperationError("ops.protection.invalid")
    previews = list_recovery_point_previews(
        store,
        args.recovery_cluster_identity,
        object_kind=args.recovery_object_kind,
        object_id=args.recovery_object_id,
        namespace=args.recovery_namespace,
        object_name=args.recovery_object_name,
        at_or_before=args.recovery_at_or_before,
    )
    print(json.dumps({
        "schemaVersion": "recovery-point-preview/v1beta1",
        "count": len(previews),
        "recoveryPoints": previews,
    }, ensure_ascii=False, sort_keys=True, indent=2))
    return 0
