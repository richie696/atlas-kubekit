# SPDX-License-Identifier: MIT
"""Operator boundary for previewing and explicitly confirming S3 retention."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import stat

from ..models import OperationError
from ..protection.policy import PolicyStore
from ..protection.s3_retention import execute_policy_retention, preview_policy_retention
from ..protection.s3_store import S3Config, S3Store
from ..reporting import atomic_json, private_directory


_ENVELOPE_VERSION = "s3-retention-confirmation/v1beta1"
_MAX_PLAN_BYTES = 64 * 1024 * 1024


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _plan_id(plan):
    return hashlib.sha256(_canonical(plan).encode("utf-8")).hexdigest()


def _plan_path(directory, plan_id):
    if not isinstance(plan_id, str) or len(plan_id) != 64 or any(
        char not in "0123456789abcdef" for char in plan_id
    ):
        raise OperationError("ops.protection.invalid")
    return private_directory(directory) / ("plan-" + plan_id + ".json")


def _read_plan(path, expected_plan_id):
    path = Path(path)
    if path.is_symlink():
        raise OperationError("ops.protection.private_file")
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > _MAX_PLAN_BYTES):
            raise OperationError("ops.protection.private_file")
        with closing(os.fdopen(fd, "rb")) as stream:
            fd = -1
            raw = stream.read(_MAX_PLAN_BYTES + 1)
        if len(raw) > _MAX_PLAN_BYTES:
            raise OperationError("ops.protection.private_file")

        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate field")
                result[key] = value
            return result

        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        if (not isinstance(envelope, dict)
                or envelope.keys() != {"schemaVersion", "planId", "plan"}
                or envelope["schemaVersion"] != _ENVELOPE_VERSION
                or envelope["planId"] != expected_plan_id
                or not isinstance(envelope["plan"], dict)
                or _plan_id(envelope["plan"]) != expected_plan_id):
            raise OperationError("ops.protection.invalid")
        return envelope["plan"]
    except OperationError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError):
        raise OperationError("ops.protection.private_file") from None
    finally:
        if fd >= 0:
            os.close(fd)


def _context(args):
    if not args.retention_cluster_identity or not args.retention_policy_id:
        raise OperationError("ops.protection.invalid")
    policy = PolicyStore(args.policy_dir).get(
        args.retention_policy_id, args.retention_cluster_identity
    )
    if policy["clusterIdentity"] != args.retention_cluster_identity:
        raise OperationError("ops.protection.invalid")
    if policy["objectKind"] == "persistentvolumeclaim":
        raise OperationError("ops.protection.invalid")
    store = S3Store(S3Config.from_env(os.environ))
    if store.target_id != policy["targetId"]:
        raise OperationError("ops.protection.invalid")
    return policy, store


def _preview(args):
    policy, store = _context(args)
    plan = preview_policy_retention(
        store, policy["clusterIdentity"], policy["policyId"], policy["retentionCount"]
    )
    plan_id = _plan_id(plan)
    path = _plan_path(args.retention_plan_dir, plan_id)
    atomic_json(path, {
        "schemaVersion": _ENVELOPE_VERSION,
        "planId": plan_id,
        "plan": plan,
    })
    return {
        "schemaVersion": _ENVELOPE_VERSION,
        "planId": plan_id,
        "clusterIdentity": plan["clusterIdentity"],
        "policyId": plan["policyId"],
        "targetId": plan["targetId"],
        "retentionCount": plan["retentionCount"],
        "protectedRecoveryPointIds": plan["protectedRecoveryPointIds"],
        "insufficientVerifiedPoints": plan["insufficientVerifiedPoints"],
        "actions": [
            {
                "recoveryPointId": action["manifest"]["recoveryPointId"],
                "deleteArtifact": action["deleteArtifact"],
            }
            for action in plan["actions"]
        ],
        "confirmation": f"DELETE {plan['clusterIdentity']}/{plan['policyId']}/{plan_id}",
    }


def _execute(args):
    if not args.retention_plan_id:
        raise OperationError("ops.protection.invalid")
    path = _plan_path(args.retention_plan_dir, args.retention_plan_id)
    plan = _read_plan(path, args.retention_plan_id)
    if (plan.get("clusterIdentity") != args.retention_cluster_identity
            or plan.get("policyId") != args.retention_policy_id):
        raise OperationError("ops.protection.invalid")
    expected = f"DELETE {plan['clusterIdentity']}/{plan['policyId']}/{args.retention_plan_id}"
    if args.retention_confirm != expected:
        raise OperationError("ops.protection.confirmation_required")
    policy, store = _context(args)
    if plan.get("retentionCount") != policy["retentionCount"]:
        raise OperationError("ops.protection.request_conflict")
    journal = path.with_name("journal-" + args.retention_plan_id + ".json")
    result = execute_policy_retention(store, plan, journal)
    path.unlink(missing_ok=True)
    return {
        "schemaVersion": "s3-retention-result/v1beta1",
        "planId": args.retention_plan_id,
        "clusterIdentity": plan["clusterIdentity"],
        "policyId": plan["policyId"],
        **result,
    }


def perform(args, tr):
    if args.action == "protection-retention-preview":
        response = _preview(args)
    elif args.action == "protection-retention-execute":
        response = _execute(args)
    else:
        raise OperationError("ops.protection.invalid")
    print(json.dumps(response, ensure_ascii=False, sort_keys=True, indent=2))
    return 0
