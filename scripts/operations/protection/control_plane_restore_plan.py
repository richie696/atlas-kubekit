# SPDX-License-Identifier: MIT
"""Build the fixed kubeadm and single-member etcd plan for one isolated target."""
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import re

from ..models import OperationError
from .control_plane_backup import FORMAT_VERSION
from .identity import public_id
from .recovery_point import read_manifest


_TARGET_ROOT = "/var/lib/atlas-kubekit/control-plane-restore/"
_ETCD_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_ETCD_POINT_VERSION = re.compile(r"etcd-[0-9]+(?:-[0-9]+){1,2}")
_KUBERNETES_VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
_ETCD_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,250}")
_REVISION_BUMP = 1_000_000_000


@dataclass(frozen=True)
class ControlPlaneRestorePlan:
    """Only authenticated, target-derived inputs needed by the remote restore engine."""
    restore_target_id: str
    node_name: str
    node_address: str
    api_endpoint: str
    kubernetes_version: str
    etcd_version: str
    etcd_image_reference: str
    etcd_data_directory: str
    snapshot_path: str
    initial_cluster_token: str
    etcd_restore_arguments: tuple[str, ...]
    kubeadm_documents: tuple[str, str]


def build_control_plane_restore_plan(manifest, verified_artifact, target):
    """Derive exact destination settings; reject ambiguity before remote writes."""
    point = read_manifest(manifest)
    try:
        target_id = target.restore_target_id
        host = target.host
        api_vip = target.api_vip
        data_directory = target.data_directory
        topology = verified_artifact.source_topology
        archived = verified_artifact.archive_manifest
        image_repository = topology.image_repository
        source_nodes = dict(topology.node_addresses)
        source_addresses = set(source_nodes.values()) | {topology.api_vip}
    except (AttributeError, TypeError, ValueError):
        raise OperationError("ops.protection.control_plane_config") from None
    public_id(target_id)
    if (point["objectKind"] != "control-plane"
            or point["formatVersion"] != FORMAT_VERSION
            or not _ETCD_POINT_VERSION.fullmatch(point["engineVersion"])
            or getattr(target, "isolated", False) is not True
            or data_directory != _TARGET_ROOT + target_id
            or not isinstance(topology.nodes, tuple)
            or topology.nodes.count("cp1") != 1
            or any(node.startswith("cp") and node != "cp1" for node in topology.nodes)
            or set(source_nodes) != set(topology.nodes)):
        raise OperationError("ops.protection.control_plane_config")
    try:
        host = str(ipaddress.IPv4Address(host))
        api_vip = str(ipaddress.IPv4Address(api_vip))
        source_addresses = {str(ipaddress.IPv4Address(address)) for address in source_addresses}
    except ipaddress.AddressValueError:
        raise OperationError("ops.protection.control_plane_config") from None
    if (host == api_vip or host in source_addresses or api_vip in source_addresses
            or not isinstance(archived, dict)
            or archived.get("clusterIdentity") != point["clusterIdentity"]
            or not _KUBERNETES_VERSION.fullmatch(archived.get("kubernetesVersion", ""))
            or archived.get("etcdVersion") != point["engineVersion"].removeprefix("etcd-").replace("-", ".")
            or not isinstance(image_repository, str)
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?(?:/[A-Za-z0-9._-]+)*",
                image_repository)):
        raise OperationError("ops.protection.control_plane_config")
    source = archived.get("etcdToolSource")
    if (not isinstance(source, dict) or source.keys() != {"version", "image", "digest"}
            or source["version"] != archived["etcdVersion"]
            or not _ETCD_VERSION.fullmatch(source["version"])
            or not isinstance(source["image"], str)
            or not _ETCD_IMAGE.fullmatch(source["image"].split("@", 1)[0])
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", source["digest"])):
        raise OperationError("ops.protection.integrity")
    image_name = source["image"].split("@", 1)[0]
    if "@" in source["image"] and source["image"].rsplit("@", 1)[1] != source["digest"]:
        raise OperationError("ops.protection.integrity")
    image_leaf = image_name.rsplit("/", 1)[-1]
    if ("/" not in image_name or ":" not in image_leaf
            or image_leaf.split(":", 1)[0] != "etcd"):
        raise OperationError("ops.protection.integrity")
    image_tag = image_leaf.rsplit(":", 1)[1]
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", image_tag)
            or not (image_tag == source["version"]
                    or image_tag.startswith(source["version"] + "-"))):
        raise OperationError("ops.protection.integrity")
    etcd_image_reference = image_name + "@" + source["digest"]

    kubernetes_version = archived["kubernetesVersion"]
    etcd_version = archived["etcdVersion"]
    api_endpoint = "{}:{}".format(api_vip, topology.api_port)
    etcd_data_directory = data_directory + "/etcd"
    snapshot_path = data_directory + "/incoming/snapshot.db"
    token_digest = hashlib.sha256("\0".join((
        point["clusterIdentity"], point["recoveryPointId"], target_id,
    )).encode("utf-8")).hexdigest()[:32]
    cluster_token = "atlas-kubekit-" + token_digest
    peer_url = "https://{}:2380".format(host)

    init_configuration = {
        "apiVersion": "kubeadm.k8s.io/v1beta4", "kind": "InitConfiguration",
        "localAPIEndpoint": {"advertiseAddress": host, "bindPort": topology.api_port},
        "nodeRegistration": {
            "name": "cp1", "criSocket": "unix:///run/containerd/containerd.sock",
            "kubeletExtraArgs": [{"name": "node-ip", "value": host}],
        },
    }
    cluster_configuration = {
        "apiVersion": "kubeadm.k8s.io/v1beta4", "kind": "ClusterConfiguration",
        "kubernetesVersion": kubernetes_version, "controlPlaneEndpoint": api_endpoint,
        "imageRepository": image_repository,
        "networking": {
            "podSubnet": topology.pod_cidr, "serviceSubnet": topology.service_cidr,
            "dnsDomain": "cluster.local",
        },
        "apiServer": {"certSANs": [host, api_vip]},
        "etcd": {"local": {
            "dataDir": etcd_data_directory,
            "imageRepository": image_name.rsplit("/", 1)[0],
            "imageTag": image_tag,
            "serverCertSANs": [host], "peerCertSANs": [host],
        }},
    }
    etcd_args = (
        "snapshot", "restore", snapshot_path,
        "--data-dir", etcd_data_directory,
        "--name", "cp1",
        "--initial-cluster", "cp1=" + peer_url,
        "--initial-cluster-token", cluster_token,
        "--initial-advertise-peer-urls", peer_url,
        "--bump-revision", str(_REVISION_BUMP), "--mark-compacted",
    )
    return ControlPlaneRestorePlan(
        restore_target_id=target_id, node_name="cp1", node_address=host,
        api_endpoint=api_endpoint, kubernetes_version=kubernetes_version,
        etcd_version=etcd_version, etcd_image_reference=etcd_image_reference,
        etcd_data_directory=etcd_data_directory, snapshot_path=snapshot_path,
        initial_cluster_token=cluster_token, etcd_restore_arguments=etcd_args,
        kubeadm_documents=tuple(json.dumps(
            document, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
        ) for document in (init_configuration, cluster_configuration)),
    )
