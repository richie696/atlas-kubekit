# SPDX-License-Identifier: MIT
"""Official 06 command for read-only source API fencing proof."""
import json

from ..models import OperationError
from ..protection.control_plane_source_fence import ControlPlaneSourceFenceStore, SignedPhysicalSourceIsolationProbe
from ..protection.control_plane_source_probe import ControlPlaneSourceIsolationProbe
from ..protection.control_plane_source_target import ControlPlaneSourceTargetStore


def perform(args, tr, *, probe_factory=ControlPlaneSourceIsolationProbe):
    cluster_identity = args.control_plane_source_cluster_identity
    target_id = args.control_plane_source_target_id
    if not cluster_identity or not target_id:
        raise OperationError("ops.protection.invalid")
    evidence_path = getattr(args, "control_plane_source_fence_evidence", None)
    source = ControlPlaneSourceTargetStore(args.profile_dir, offline=evidence_path is not None).resolve(cluster_identity)
    if source.source_target_id != target_id:
        raise OperationError("ops.protection.reference_missing")
    probe = (SignedPhysicalSourceIsolationProbe(ControlPlaneSourceFenceStore(args.profile_dir), evidence_path)
             if evidence_path is not None else probe_factory())
    report = probe.inspect_registered_source(source)
    payload = {
        "schemaVersion": "control-plane-source-isolation/v1beta1",
        "scope": "read-only-source-control-plane-and-api-vip",
        "restorePermitted": False,
        "sourceTargetId": report.source_target_id,
        "clusterIdentity": report.cluster_identity,
        "apiVIP": report.api_vip,
        "sourceHostname": report.hostname,
        "checks": list(report.checks),
    }
    if report.evidence_id is not None:
        payload.update(scope="read-only-source-physical-isolation", evidenceId=report.evidence_id,
                       assetId=report.asset_id, expiresAt=report.expires_at)
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
    return 0
