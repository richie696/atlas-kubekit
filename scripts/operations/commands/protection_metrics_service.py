# SPDX-License-Identifier: MIT
"""Manage the host-side private backup metrics exporter service."""
from ..models import OperationError
from ..protection import metrics_systemd


def perform(args, tr):
    if args.target:
        raise OperationError("ops.change.invalid_parameters")
    if (args.action == "protection-metrics-service-remove"
            and args.confirm != "protection-metrics"):
        raise OperationError("ops.error.confirm")
    try:
        if args.action == "protection-metrics-service-install":
            paths = {
                "policy_directory": args.policy_dir,
                "history_directory": args.protection_history_dir,
                "profile_directory": args.profile_dir,
            }
            result = metrics_systemd.install(
                paths, bind_address=args.metrics_bind_address, port=args.metrics_port)
            print(tr("ops.protection.metrics_service_installed", result["unit"],
                     result["token_file"]))
            return 0
        if args.action == "protection-metrics-service-status":
            active = metrics_systemd.status()
            print(tr("ops.protection.metrics_service_status",
                     tr("ops.protection.scheduler_service_active" if active
                        else "ops.protection.scheduler_service_inactive")))
            return 0 if active else 1
        if args.action == "protection-metrics-service-remove":
            result = metrics_systemd.remove()
            print(tr("ops.protection.metrics_service_removed", result["unit"]))
            return 0
    except ValueError as error:
        message = str(error)
        if message == "systemd user manager is unavailable":
            raise OperationError("ops.protection.scheduler_systemd_unavailable") from None
        if message.startswith("enable user lingering with: "):
            raise OperationError("ops.protection.scheduler_linger_required",
                                 message.removeprefix("enable user lingering with: ")) from None
        raise OperationError("ops.protection.metrics_service_failed") from None
    return 2
