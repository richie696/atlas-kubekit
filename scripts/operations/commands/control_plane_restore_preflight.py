# SPDX-License-Identifier: MIT
"""Official 06 command for the non-mutating control-plane target probe."""
import json

from ..protection.control_plane_restore_probe import ControlPlaneRestoreTargetProbe
from ..protection.control_plane_restore_target import ControlPlaneRestoreTargetStore
from ..models import OperationError


def perform(args, tr, *, probe_factory=ControlPlaneRestoreTargetProbe):
    target_id = args.control_plane_restore_target_id
    if not target_id:
        raise OperationError("ops.protection.invalid")
    target = ControlPlaneRestoreTargetStore(args.profile_dir).resolve(target_id)
    report = probe_factory().inspect_target(target)
    print(json.dumps({
        "schemaVersion": "control-plane-restore-preflight/v1beta1",
        "scope": "read-only-target-host-and-api-vip",
        "restorePermitted": False,
        "restoreTargetId": report.restore_target_id,
        "targetHostname": report.hostname,
        "targetAddress": report.host,
        "targetAddresses": list(report.target_addresses),
        "apiVIP": report.api_vip,
        "apiPort": report.api_port,
        "resolvedApiVIPAddresses": list(report.resolved_api_vip_addresses),
        "operatingSystem": report.operating_system,
        "architecture": report.architecture,
        "kubeadmVersion": report.kubeadm_version,
        "checks": list(report.checks),
    }, ensure_ascii=False, sort_keys=True, indent=2))
    return 0
