# SPDX-License-Identifier: MIT
"""Manage the local P3 scheduler service lifecycle."""
from ..models import OperationError
from ..protection import scheduler_systemd


def perform(args, tr):
    if args.target:
        raise OperationError("ops.change.invalid_parameters")
    if (args.action == "protection-scheduler-service-remove"
            and args.confirm != "backup-scheduler"):
        raise OperationError("ops.error.confirm")
    try:
        if args.action == "protection-scheduler-service-install":
            paths = {
                "policy_directory": args.policy_dir,
                "history_directory": args.protection_history_dir,
                "profile_directory": args.profile_dir,
                "artifact_directory": args.protection_artifact_dir,
                "schedule_directory": args.schedule_dir,
                "kubeconfig": args.kubeconfig,
                "control_target": args.control_target,
                "ssh_identity": args.ssh_identity,
                "ssh_config": args.ssh_config,
            }
            result = scheduler_systemd.install(paths)
            print(tr("ops.protection.scheduler_service_installed", result["unit"]))
            return 0
        if args.action == "protection-scheduler-service-status":
            active = scheduler_systemd.status()
            print(tr("ops.protection.scheduler_service_status",
                     tr("ops.protection.scheduler_service_active" if active
                        else "ops.protection.scheduler_service_inactive")))
            return 0 if active else 1
        if args.action == "protection-scheduler-service-remove":
            result = scheduler_systemd.remove()
            print(tr("ops.protection.scheduler_service_removed", result["unit"]))
            return 0
    except ValueError as error:
        message = str(error)
        if message == "systemd user manager is unavailable":
            raise OperationError("ops.protection.scheduler_systemd_unavailable") from None
        if message.startswith("enable user lingering with: "):
            raise OperationError("ops.protection.scheduler_linger_required",
                                 message.removeprefix("enable user lingering with: ")) from None
        raise OperationError("ops.protection.scheduler_service_failed") from None
    return 2
