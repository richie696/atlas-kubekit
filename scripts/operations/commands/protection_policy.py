# SPDX-License-Identifier: MIT
"""Local command handlers for creating and reading versioned backup policies."""
from ..models import OperationError
from ..protection.policy import PolicyStore


def perform(args, tr):
    store = PolicyStore(args.policy_dir)
    if args.action == "protection-policy-save":
        policy = {
            "schemaVersion": "backup-policy/v1beta2",
            "policyId": args.policy_id,
            "clusterIdentity": args.policy_cluster_identity,
            "objectKind": args.policy_object_kind,
            "objectId": args.policy_object_id,
            "namespace": args.policy_namespace,
            "objectName": args.policy_object_name,
            "periodSeconds": args.policy_period_seconds,
            "retentionCount": args.policy_retention_count,
            "targetId": args.policy_target_id,
            "credentialRef": args.policy_credential_ref,
            "sourceConfigRef": args.policy_source_config_ref,
            "recoveryKeyRef": args.policy_recovery_key_ref,
            "enabled": not args.policy_disabled,
        }
        saved = store.save(policy)
        path = store.path_for(saved)
        print(tr("ops.protection.policy_saved", saved["policyId"], str(path)))
        return 0
    if args.action == "protection-policy-show":
        if not args.policy_id:
            raise OperationError("ops.protection.invalid")
        policies = (store.get(args.policy_id, args.policy_cluster_identity),)
    elif args.action == "protection-policy-list":
        policies = store.list()
    else:
        raise OperationError("ops.protection.invalid")
    if not policies:
        print(tr("ops.protection.policy_empty"))
        return 0
    for policy in policies:
        print(tr(
            "ops.protection.policy_line",
            policy["policyId"], policy["clusterIdentity"], policy["objectKind"],
            policy["namespace"] or "-", policy["objectName"], policy["objectId"],
            policy["periodSeconds"], policy["retentionCount"], policy["targetId"],
            policy["credentialRef"], policy["sourceConfigRef"] or "-",
            policy["recoveryKeyRef"] or "-",
            tr("ops.protection.enabled" if policy["enabled"]
               else "ops.protection.disabled"),
        ))
    return 0
