# SPDX-License-Identifier: MIT
import unittest

from scripts.addons.longhorn_stale_hook import classify


def fixtures():
    image = "docker.io/longhornio/longhorn-manager:v1.13.0"
    job_uid = "job-uid-12345678"
    pod_name = "longhorn-uninstall-abcde"
    job = {
        "metadata": {
            "name": "longhorn-uninstall",
            "uid": job_uid,
            "creationTimestamp": "2026-12-01T11:53:07Z",
            "labels": {
                "app.kubernetes.io/managed-by": "Helm",
                "app.kubernetes.io/instance": "longhorn",
                "app.kubernetes.io/name": "longhorn",
            },
            "annotations": {"helm.sh/hook": "pre-delete"},
        },
        "spec": {"template": {"spec": {"containers": [{"image": image}]}}},
        "status": {
            "failed": 1,
            "conditions": [
                {"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}
            ],
        },
    }
    release = {
        "info": {
            "status": "deployed",
            "last_deployed": "2026-12-01T11:55:10Z",
        }
    }
    events = [
        {
            "reason": "SuccessfulCreate",
            "involvedObject": {"kind": "Job", "uid": job_uid},
            "message": "Created pod: " + pod_name,
        },
        {
            "reason": "Failed",
            "involvedObject": {"kind": "Pod", "name": pod_name},
            "message": 'Failed to pull image "' + image + '": timeout',
        },
    ]
    return job, release, [], events


class LonghornStaleHookTest(unittest.TestCase):
    def test_allows_only_older_failed_pull_hook_without_storage(self):
        self.assertEqual(classify(*fixtures(), 0, 0, 0), ("safe", "stale-empty-cluster-hook"))

    def test_preserves_hooks_when_owner_release_or_failure_is_uncertain(self):
        job, release, pods, events = fixtures()
        changed = {**job, "metadata": {**job["metadata"], "labels": {}}}
        self.assertEqual(classify(changed, release, pods, events, 0, 0, 0)[0], "unowned")
        self.assertEqual(classify(job, {**release, "info": {"status": "uninstalling",
                                                            "last_deployed": "2026-12-01T11:55:10Z"}},
                                 pods, events, 0, 0, 0)[0], "release")
        self.assertEqual(classify(job, release, pods, [], 0, 0, 0)[0], "active")

    def test_preserves_hooks_if_any_storage_object_exists(self):
        job, release, pods, events = fixtures()
        self.assertEqual(classify(job, release, pods, events, 0, 1, 0)[0], "storage")

    def test_accepts_pending_image_pull_and_absent_job(self):
        job, release, _, events = fixtures()
        pod = {
            "status": {"phase": "Pending", "containerStatuses": [
                {"state": {"waiting": {"reason": "ImagePullBackOff"}}}
            ]}
        }
        self.assertEqual(classify(job, release, [pod], events, 0, 0, 0)[0], "safe")
        self.assertEqual(classify({}, {}, [], [], 0, 0, 0)[0], "absent")


if __name__ == "__main__":
    unittest.main()
