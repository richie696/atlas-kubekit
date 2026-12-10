# SPDX-License-Identifier: MIT
"""Inspect an orphaned Longhorn Helm pre-delete hook without mutating the cluster."""
from datetime import datetime
import json
import subprocess
import sys


NAMESPACE = "longhorn-system"
JOB_NAME = "longhorn-uninstall"
EXPECTED_IMAGE_PREFIX = "docker.io/longhornio/longhorn-manager:"


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError()
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _job_image_is_expected(job):
    containers = job.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    return (
        len(containers) == 1
        and isinstance(containers[0].get("image"), str)
        and containers[0]["image"].startswith(EXPECTED_IMAGE_PREFIX)
    )


def _failed_only_on_image_pull(job, pods, events):
    if pods:
        waiting = [
            status.get("state", {}).get("waiting", {}).get("reason")
            for pod in pods
            for status in pod.get("status", {}).get("containerStatuses", [])
        ]
        return (
            all(pod.get("status", {}).get("phase") == "Pending" for pod in pods)
            and bool(waiting)
            and all(reason in ("ErrImagePull", "ImagePullBackOff") for reason in waiting)
        )

    status = job.get("status", {})
    terminal = status.get("failed", 0) > 0 and any(
        condition.get("type") == "Failed"
        and condition.get("status") == "True"
        and condition.get("reason") in ("DeadlineExceeded", "BackoffLimitExceeded")
        for condition in status.get("conditions", [])
    )
    if not terminal:
        return False

    job_uid = job.get("metadata", {}).get("uid")
    pod_names = set()
    for event in events:
        obj = event.get("involvedObject", {})
        message = event.get("message", "")
        if (
            obj.get("uid") == job_uid
            and obj.get("kind") == "Job"
            and event.get("reason") == "SuccessfulCreate"
            and message.startswith("Created pod: ")
        ):
            pod_names.add(message.removeprefix("Created pod: ").strip())
    return any(
        event.get("involvedObject", {}).get("kind") == "Pod"
        and event.get("involvedObject", {}).get("name") in pod_names
        and "Failed to pull image" in event.get("message", "")
        and EXPECTED_IMAGE_PREFIX in event.get("message", "")
        for event in events
    )


def classify(job, release, pods, events, pv_count, pvc_count, volume_count):
    """Return (decision, reason), permitting only a provably stale empty-cluster hook."""
    if not job:
        return "absent", "no-hook"
    metadata = job.get("metadata", {})
    labels = metadata.get("labels", {})
    annotations = metadata.get("annotations", {})
    owned = (
        metadata.get("name") == JOB_NAME
        and labels.get("app.kubernetes.io/managed-by") == "Helm"
        and labels.get("app.kubernetes.io/instance") == "longhorn"
        and labels.get("app.kubernetes.io/name") == "longhorn"
        and annotations.get("helm.sh/hook") == "pre-delete"
        and _job_image_is_expected(job)
    )
    if not owned:
        return "unowned", "unexpected-owner-or-image"

    try:
        created = _timestamp(metadata.get("creationTimestamp"))
        deployed = _timestamp(release.get("info", {}).get("last_deployed"))
    except (TypeError, ValueError):
        return "release", "invalid-release-time"
    if release.get("info", {}).get("status") != "deployed" or created >= deployed:
        return "release", "release-not-newer-than-hook"

    if not _failed_only_on_image_pull(job, pods, events):
        return "active", "hook-not-proven-image-pull-failure"
    if any(count != 0 for count in (pv_count, pvc_count, volume_count)):
        return "storage", "storage-objects-exist"
    return "safe", "stale-empty-cluster-hook"


def _run_json(command, allow_empty=False):
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=45,
        check=False,
    )
    if result.returncode:
        raise RuntimeError()
    if allow_empty and not result.stdout.strip():
        return {}
    return json.loads(result.stdout)


def inspect_cluster():
    job = _run_json(
        ["kubectl", "-n", NAMESPACE, "get", "job", JOB_NAME, "--ignore-not-found=true", "-o", "json"],
        allow_empty=True,
    )
    if not job:
        return "absent"
    release = _run_json(["helm", "status", "longhorn", "-n", NAMESPACE, "-o", "json"])
    pods = _run_json(
        ["kubectl", "-n", NAMESPACE, "get", "pods", "-l", "job-name=longhorn-uninstall", "-o", "json"]
    ).get("items", [])
    events = _run_json(["kubectl", "-n", NAMESPACE, "get", "events", "-o", "json"]).get("items", [])
    pvs = _run_json(["kubectl", "get", "pv", "-o", "json"]).get("items", [])
    pvcs = _run_json(["kubectl", "get", "pvc", "-A", "-o", "json"]).get("items", [])
    volumes = _run_json(
        ["kubectl", "-n", NAMESPACE, "get", "volumes.longhorn.io", "-o", "json"]
    ).get("items", [])
    decision, _reason = classify(job, release, pods, events, len(pvs), len(pvcs), len(volumes))
    return decision


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] != "inspect":
        print("error")
        raise SystemExit(0)
    try:
        print(inspect_cluster())
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        print("error")
