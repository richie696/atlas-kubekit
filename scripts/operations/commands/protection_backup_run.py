# SPDX-License-Identifier: MIT
"""Run one persisted backup policy through the shared P4 runtime."""
import uuid

from ..models import OperationError
from ..protection.runtime_factory import create_local_runtime


def perform(args, tr):
    if args.action != "protection-backup-run" or not args.policy_id or not args.policy_cluster_identity:
        raise OperationError("ops.protection.invalid")
    request_id = args.request_id or "req-" + uuid.uuid4().hex
    runtime = create_local_runtime(
        policy_directory=args.policy_dir,
        history_directory=args.protection_history_dir,
        profile_directory=args.profile_dir,
        artifact_directory=args.protection_artifact_dir,
        kubeconfig=args.kubeconfig, control_target=args.control_target,
        ssh_identity=args.ssh_identity, ssh_config=args.ssh_config,
    )
    result = runtime.execute(args.policy_cluster_identity, args.policy_id, request_id)
    record = result["record"]
    point_id = record["recoveryPointId"] or "-"
    print(tr("ops.protection.backup_run_result", result["state"], request_id, point_id))
    # Reuse the same request ID after publication-unknown or failure to make
    # retries idempotent and reconcile any possibly completed remote write.
    return 0 if result["state"] == "published" else 1
