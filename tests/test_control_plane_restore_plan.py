# SPDX-License-Identifier: MIT
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_artifact import (
    _parse_restore_cluster_config,
)
from scripts.operations.protection.control_plane_restore_plan import (
    build_control_plane_restore_plan,
)
from scripts.operations.protection.control_plane_backup import FORMAT_VERSION


class ControlPlaneRestorePlanTest(unittest.TestCase):
    def setUp(self):
        self.point = json.loads((Path(__file__).resolve().parents[1]
                                 / "examples/recovery-point-manifests.json").read_text())[1]
        self.point["engineVersion"] = "etcd-3-6-5"
        self.point["formatVersion"] = FORMAT_VERSION
        self.artifact = SimpleNamespace(
            archive_manifest={
                "clusterIdentity": self.point["clusterIdentity"],
                "kubernetesVersion": "v1.36.6", "etcdVersion": "3.6.5",
                "etcdToolSource": {"version": "3.6.5",
                                   "image": "registry.k8s.io/etcd:3.6.5-0",
                                   "digest": "sha256:" + "a" * 64},
            },
            source_topology=_parse_restore_cluster_config(b"""NODES=(lb1 lb2 cp1 w1)
PROFILE=standard
CLUSTER_PURPOSE=application
VIP=10.20.1.30
API_PORT=6443
POD_CIDR=10.244.0.0/16
SVC_CIDR=10.96.0.0/12
K8S_IMAGE_REPOSITORY=registry.k8s.io
IP[lb1]=10.20.1.21
IP[lb2]=10.20.1.22
IP[cp1]=10.20.1.23
IP[w1]=10.20.1.24
"""),
        )
        self.target = SimpleNamespace(
            restore_target_id="cp-dr-isolated-01", host="10.20.1.27",
            api_vip="10.20.1.31",
            data_directory="/var/lib/atlas-kubekit/control-plane-restore/cp-dr-isolated-01",
            isolated=True,
        )

    def test_plan_is_fully_bound_to_target_versions_and_revision_recovery(self):
        plan = build_control_plane_restore_plan(self.point, self.artifact, self.target)
        self.assertEqual(plan.node_name, "cp1")
        self.assertEqual(plan.node_address, "10.20.1.27")
        self.assertEqual(plan.api_endpoint, "10.20.1.31:6443")
        self.assertEqual(plan.etcd_image_reference,
                         "registry.k8s.io/etcd:3.6.5-0@sha256:" + "a" * 64)
        self.assertIn("--bump-revision", plan.etcd_restore_arguments)
        self.assertIn("--mark-compacted", plan.etcd_restore_arguments)
        self.assertNotIn("--skip-hash-check", plan.etcd_restore_arguments)
        init, cluster = (json.loads(document) for document in plan.kubeadm_documents)
        self.assertEqual(init["localAPIEndpoint"]["advertiseAddress"], "10.20.1.27")
        self.assertEqual(cluster["controlPlaneEndpoint"], "10.20.1.31:6443")
        self.assertEqual(cluster["apiServer"]["certSANs"], ["10.20.1.27", "10.20.1.31"])
        self.assertEqual(cluster["networking"]["podSubnet"], "10.244.0.0/16")
        self.assertEqual(cluster["networking"]["serviceSubnet"], "10.96.0.0/12")
        self.assertEqual(cluster["etcd"]["local"]["dataDir"], plan.etcd_data_directory)
        self.assertEqual(cluster["etcd"]["local"]["imageRepository"], "registry.k8s.io")
        self.assertEqual(cluster["etcd"]["local"]["imageTag"], "3.6.5-0")
        self.assertEqual(plan.etcd_restore_arguments[-1], "--mark-compacted")
        self.assertEqual(plan.etcd_restore_arguments[-3:],
                         ("--bump-revision", "1000000000", "--mark-compacted"))
        self.assertEqual(
            plan.initial_cluster_token,
            build_control_plane_restore_plan(self.point, self.artifact, self.target)
            .initial_cluster_token,
        )
        encoded = "\n".join(plan.kubeadm_documents)
        self.assertNotIn("10.20.1.23", encoded)
        self.assertNotIn("10.20.1.30", encoded)

    def test_plan_rejects_target_overlap_non_ipv4_and_untrusted_data_path(self):
        for changes in ({"host": "10.20.1.23"}, {"api_vip": "10.20.1.30"},
                        {"host": "cp-dr.example.test"},
                        {"data_directory": "/tmp/restore"}, {"isolated": False}):
            with self.subTest(changes=changes):
                target = SimpleNamespace(**{**vars(self.target), **changes})
                with self.assertRaises(OperationError):
                    build_control_plane_restore_plan(self.point, self.artifact, target)

    def test_plan_rejects_artifact_or_etcd_tool_version_drift(self):
        artifact = SimpleNamespace(**vars(self.artifact))
        artifact.archive_manifest = dict(self.artifact.archive_manifest,
                                         etcdToolSource={
                                             **self.artifact.archive_manifest["etcdToolSource"],
                                             "version": "3.6.4"})
        with self.assertRaises(OperationError):
            build_control_plane_restore_plan(self.point, artifact, self.target)
        artifact.archive_manifest = dict(self.artifact.archive_manifest,
                                         kubernetesVersion="latest")
        with self.assertRaises(OperationError):
            build_control_plane_restore_plan(self.point, artifact, self.target)

    def test_plan_rejects_image_digest_or_repository_injection(self):
        for image, digest in (("registry.k8s.io/etcd:3.6.5-0@sha256:" + "b" * 64,
                               "sha256:" + "a" * 64),
                              ("--flag/etcd:3.6.5", "sha256:" + "a" * 64),
                              ("etcd:3.6.5", "sha256:" + "a" * 64),
                              ("registry.k8s.io/etcd:3.6.4-0", "sha256:" + "a" * 64)):
            with self.subTest(image=image):
                artifact = SimpleNamespace(**vars(self.artifact))
                artifact.archive_manifest = dict(self.artifact.archive_manifest,
                    etcdToolSource={"version": "3.6.5", "image": image, "digest": digest})
                with self.assertRaises(OperationError):
                    build_control_plane_restore_plan(self.point, artifact, self.target)


if __name__ == "__main__":
    unittest.main()
