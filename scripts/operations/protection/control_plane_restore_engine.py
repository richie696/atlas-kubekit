# SPDX-License-Identifier: MIT
"""Fixed, host-pinned SSH implementation of the C2 single-CP restore port."""
import base64
import hashlib
import json
import re
import shlex

from ..adapters.pinned_ssh import PinnedSSH
from ..models import OperationError
from .control_plane_restore_execution import ControlPlaneRestoreEngineResult
from .control_plane_restore_plan import build_control_plane_restore_plan
from .control_plane_restore_probe import ControlPlaneRestoreTargetProbe
from .control_plane_restore_transport import ControlPlaneRestoreArtifactStager
from .control_plane_restore_materials import ControlPlaneRestoreMaterializer
from .control_plane_source_probe import ControlPlaneSourceIsolationGate
from .recovery_point import read_manifest


_TARGET_ROOT = "/var/lib/atlas-kubekit/control-plane-restore/"
_STAGE_SCHEMA = "control-plane-restore-engine/v1beta1"
_REMOTE = r'''import base64, fcntl, hashlib, ipaddress, json, os, pathlib, shutil, socket, stat, subprocess, sys, tempfile, time
cfg = json.loads(base64.b64decode("@CONFIG@"))
target_id = cfg["targetId"]
base = pathlib.Path(cfg["base"])
prefix = pathlib.Path("/var/lib/atlas-kubekit/control-plane-restore")
if (cfg["schemaVersion"] != "control-plane-restore-engine/v1beta1"
        or base != prefix / target_id
        or not __import__("re").fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", target_id)):
    raise SystemExit(2)

def require(value, code):
    if not value:
        raise RuntimeError(code)

def private_file(path, mode=0o600):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
            and stat.S_IMODE(info.st_mode) == mode and info.st_nlink == 1, "private-file")

def safe_material_path(path):
    current = path.parent
    while current != rootfs.parent:
        info = current.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and stat.S_IMODE(info.st_mode) == 0o700, "material-directory-invalid")
        if current == rootfs:
            break
        current = current.parent
    require(current == rootfs, "material-path-invalid")

def digest_file(path, size, sha256):
    private_file(path)
    require(path.stat().st_size == size, "material-size")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    require(digest.hexdigest() == sha256, "material-hash")

def run(args, *, timeout=300, input_bytes=None):
    try:
        result = subprocess.run(args, input=input_bytes, stdin=None if input_bytes else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("command-unknown") from None
    if result.returncode:
        raise RuntimeError("command-failed")
    return result.stdout

def atomic_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(value, output, sort_keys=True, separators=(",", ":"))
        output.flush(); os.fsync(output.fileno())
    os.replace(temporary, path)

def phase(name, state):
    atomic_json(base / "engine-state.json", {
        "schemaVersion": cfg["schemaVersion"], "targetId": target_id,
        "clusterIdentity": cfg["clusterIdentity"], "phase": name, "state": state,
    })

def assert_empty_target():
    state_paths = ("/etc/kubernetes/admin.conf", "/etc/kubernetes/pki",
        "/etc/kubernetes/manifests/kube-apiserver.yaml",
        "/etc/kubernetes/manifests/kube-controller-manager.yaml",
        "/etc/kubernetes/manifests/kube-scheduler.yaml",
        "/etc/kubernetes/manifests/etcd.yaml", "/var/lib/etcd/member",
        "/var/lib/kubelet/config.yaml", "/var/lib/kubelet/pki/kubelet-client-current.pem")
    require(not any(pathlib.Path(value).exists() or pathlib.Path(value).is_symlink()
                    for value in state_paths), "target-state-present")
    active = subprocess.run(["systemctl", "is-active", "--quiet", "kubelet"], check=False).returncode
    require(active in (3, 4), "kubelet-not-stopped")
    addresses = set()
    links = json.loads(run(["ip", "-j", "-4", "addr", "show"], timeout=15))
    for link in links:
        for address in link.get("addr_info", []):
            if address.get("family") == "inet":
                addresses.add(str(ipaddress.IPv4Address(address["local"])))
    require(cfg["nodeAddress"] in addresses, "target-address-changed")
    require(cfg["apiVIP"] not in addresses, "target-vip-owned-by-node")
    require(subprocess.run(["systemctl", "is-active", "--quiet", "containerd"], check=False).returncode == 0,
            "containerd-not-active")
    version = run(["kubeadm", "version", "-o", "short"], timeout=15).decode().strip()
    require(version == cfg["kubernetesVersion"], "kubeadm-version-changed")

incoming = base / "incoming"
materials = incoming / "materials"
rootfs = materials / "rootfs"
require(base.is_dir() and not base.is_symlink(), "stage-missing")
base_info = base.lstat()
require(base_info.st_uid == 0 and stat.S_IMODE(base_info.st_mode) == 0o700, "stage-permissions")
lock_fd = os.open(base / "engine.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
with os.fdopen(lock_fd, "r+b") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require((incoming / "payload.tar").is_file(), "archive-stage-missing")
    payload = incoming / "payload.tar"
    private_file(payload)
    payload_digest = hashlib.sha256()
    with payload.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            payload_digest.update(block)
    require(payload.stat().st_size == cfg["archiveSize"]
            and payload_digest.hexdigest() == cfg["archiveSha256"], "archive-stage-hash")
    marker_path = materials / "stage.json"
    private_file(marker_path)
    for directory in (incoming, materials):
        directory_info = directory.lstat()
        require(stat.S_ISDIR(directory_info.st_mode) and directory_info.st_uid == 0
                and stat.S_IMODE(directory_info.st_mode) == 0o700, "stage-directory-invalid")
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    require(marker == cfg["materialsMarker"], "materials-marker-mismatch")
    root_info = rootfs.lstat()
    require(stat.S_ISDIR(root_info.st_mode) and root_info.st_uid == 0
            and stat.S_IMODE(root_info.st_mode) == 0o700, "materials-root-invalid")
    for relative, record in cfg["records"].items():
        path = rootfs / relative
        safe_material_path(path)
        require(not path.is_symlink(), "material-symlink")
        digest_file(path, record["size"], record["sha256"])
    for checkpoint in (base / "engine-state.json", base / "engine-state.json.tmp"):
        require(not checkpoint.exists() and not checkpoint.is_symlink(),
                "prior-restore-attempt-present")
    assert_empty_target()

    phase("kubeadm-config-validation", "running")
    run(["kubeadm", "config", "validate", "--config", "/dev/stdin"], timeout=60,
        input_bytes=cfg["kubeadmConfiguration"].encode("utf-8"))
    phase("target-preflight", "complete")
    snapshot_source = rootfs / "snapshot.db"
    snapshot_record = cfg["records"]["snapshot.db"]
    snapshot = incoming / "snapshot.db"
    if snapshot.exists() or snapshot.is_symlink():
        digest_file(snapshot, snapshot_record["size"], snapshot_record["sha256"])
    else:
        source_fd = os.open(snapshot_source, os.O_RDONLY | os.O_NOFOLLOW)
        target_fd = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(source_fd, "rb") as source, os.fdopen(target_fd, "wb") as destination:
            shutil.copyfileobj(source, destination, 1024 * 1024)
            destination.flush(); os.fsync(destination.fileno())
    digest_file(snapshot, snapshot_record["size"], snapshot_record["sha256"])

    phase("etcd-image-pull", "running")
    run(["ctr", "-n", "k8s.io", "images", "pull", "--platform", "linux/amd64",
         cfg["etcdImageReference"]], timeout=900)
    run(["ctr", "-n", "k8s.io", "images", "tag", "--force",
         cfg["etcdImageReference"], cfg["etcdTaggedImage"]], timeout=120)
    image_mount = "type=bind,src=" + str(snapshot) + ",dst=" + str(snapshot) + ",options=rbind:ro"
    status = run(["ctr", "-n", "k8s.io", "run", "--rm", "--user", "0:0",
         "--mount", image_mount, cfg["etcdImageReference"], "atlas-c2-snapshot-status",
         "/usr/local/bin/etcdutl", "snapshot", "status", "--write-out=json", str(snapshot)], timeout=120)
    try:
        snapshot_status = json.loads(status.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise RuntimeError("snapshot-status-invalid") from None
    require(isinstance(snapshot_status, dict)
            and type(snapshot_status.get("revision")) is int and snapshot_status["revision"] >= 0,
            "snapshot-status-invalid")
    phase("etcd-image-pull", "complete")

    phase("etcd-snapshot-restore", "running")
    etcd_data = pathlib.Path(cfg["etcdDataDirectory"])
    require(etcd_data == base / "etcd" and not etcd_data.exists() and not etcd_data.is_symlink(),
            "etcd-data-directory-not-empty")
    etcd_data.mkdir(mode=0o700)
    data_mount = "type=bind,src=" + str(etcd_data) + ",dst=" + str(etcd_data) + ",options=rbind"
    restore_args = ["/usr/local/bin/etcdutl", *cfg["etcdRestoreArguments"]]
    run(["ctr", "-n", "k8s.io", "run", "--rm", "--user", "0:0",
         "--mount", "type=bind,src=" + str(snapshot) + ",dst=" + str(snapshot) + ",options=rbind:ro",
         "--mount", data_mount, cfg["etcdImageReference"], "atlas-c2-snapshot-restore",
         *restore_args], timeout=900)
    require((etcd_data / "member" / "snap" / "db").is_file(), "etcd-restore-output-missing")
    phase("etcd-snapshot-restore", "complete")

    phase("kubeadm-bootstrap", "running")
    pki = pathlib.Path("/etc/kubernetes/pki")
    pki.mkdir(parents=True, mode=0o700, exist_ok=False)
    for relative in cfg["caFiles"]:
        source = rootfs / relative
        destination = pathlib.Path("/etc/kubernetes") / relative.removeprefix("etc/kubernetes/")
        destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        require(not destination.exists() and not destination.is_symlink(), "pki-destination-exists")
        shutil.copyfile(source, destination, follow_symlinks=False)
        os.chmod(destination, 0o600)
    config_path = base / "kubeadm.yaml"
    fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(cfg["kubeadmConfiguration"])
        output.flush(); os.fsync(output.fileno())
    run(["kubeadm", "init", "phase", "certs", "all", "--config", str(config_path)], timeout=180)
    run(["kubeadm", "init", "phase", "kubeconfig", "all", "--config", str(config_path)], timeout=180)
    api_cert = pathlib.Path("/etc/kubernetes/pki/apiserver.crt")
    ca_cert = pathlib.Path("/etc/kubernetes/pki/ca.crt")
    run(["openssl", "verify", "-CAfile", str(ca_cert), str(api_cert)], timeout=30)
    run(["openssl", "x509", "-in", str(api_cert), "-checkip", cfg["nodeAddress"], "-noout"], timeout=30)
    run(["openssl", "x509", "-in", str(api_cert), "-checkip", cfg["apiVIP"], "-noout"], timeout=30)
    run(["kubeadm", "init", "phase", "etcd", "local", "--config", str(config_path)], timeout=180)
    run(["kubeadm", "init", "phase", "control-plane", "all", "--config", str(config_path)], timeout=180)
    manifests = pathlib.Path("/etc/kubernetes/manifests")
    for name in ("etcd.yaml", "kube-apiserver.yaml", "kube-controller-manager.yaml", "kube-scheduler.yaml"):
        require((manifests / name).is_file(), "static-manifest-missing")
    etcd_manifest = (manifests / "etcd.yaml").read_text(encoding="utf-8")
    require(str(etcd_data) in etcd_manifest, "etcd-manifest-data-dir-mismatch")
    run(["kubeadm", "init", "phase", "kubelet-start", "--config", str(config_path)], timeout=180)
    run(["systemctl", "enable", "--now", "kubelet"], timeout=60)
    phase("kubeadm-bootstrap", "complete")

    phase("api-ready", "running")
    deadline = time.monotonic() + 240
    api_url = "https://" + cfg["apiVIP"] + ":" + str(cfg["apiPort"]) + "/readyz"
    while time.monotonic() < deadline:
        result = subprocess.run(["curl", "--silent", "--show-error", "--fail", "--max-time", "5",
            "--cacert", str(ca_cert), "--resolve",
            cfg["apiVIP"] + ":" + str(cfg["apiPort"]) + ":" + cfg["nodeAddress"], api_url],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
        if result.returncode == 0 and result.stdout.strip() == b"ok":
            phase("api-ready", "complete")
            print(json.dumps({"schemaVersion": cfg["schemaVersion"], "targetId": target_id,
                "apiEndpoint": cfg["apiEndpoint"], "clusterIdentity": cfg["clusterIdentity"],
                "status": "ready"}, sort_keys=True, separators=(",", ":")))
            raise SystemExit(0)
        time.sleep(3)
    raise RuntimeError("api-ready-timeout")
'''

_REMOTE_FINALIZE = r'''import json, os, pathlib, shutil, stat, sys
cfg = json.loads(sys.argv[1])
base = pathlib.Path(cfg["base"])
prefix = pathlib.Path("/var/lib/atlas-kubekit/control-plane-restore")
if base != prefix / cfg["targetId"]:
    raise SystemExit(2)

def require(value):
    if not value:
        raise RuntimeError("cleanup-precondition")

state_path = base / "engine-state.json"
base_info = base.lstat()
require(stat.S_ISDIR(base_info.st_mode) and base_info.st_uid == 0
        and stat.S_IMODE(base_info.st_mode) == 0o700)
state_info = state_path.lstat()
require(stat.S_ISREG(state_info.st_mode) and state_info.st_uid == 0
        and stat.S_IMODE(state_info.st_mode) == 0o600 and state_info.st_nlink == 1)
state = json.loads(state_path.read_text(encoding="utf-8"))
require(state == {"schemaVersion": "control-plane-restore-engine/v1beta1",
    "targetId": cfg["targetId"], "clusterIdentity": cfg["clusterIdentity"],
    "phase": "api-ready", "state": "complete"})
incoming = base / "incoming"
if incoming.exists() or incoming.is_symlink():
    info = incoming.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
            and stat.S_IMODE(info.st_mode) == 0o700)
    expected_files = {"payload.tar", "snapshot.db", "materials/stage.json"}
    expected_materials = {
        "var/lib/k8s-deploy/cluster.conf", "etc/kubernetes/pki/ca.crt",
        "etc/kubernetes/pki/ca.key", "etc/kubernetes/pki/front-proxy-ca.crt",
        "etc/kubernetes/pki/front-proxy-ca.key", "etc/kubernetes/pki/sa.key",
        "etc/kubernetes/pki/sa.pub", "etc/kubernetes/pki/etcd/ca.crt",
        "etc/kubernetes/pki/etcd/ca.key", "snapshot.db",
    }
    expected_directories = {"materials", "materials/rootfs"}
    for relative in expected_materials:
        parts = pathlib.PurePosixPath(relative).parts
        for index in range(1, len(parts)):
            expected_directories.add("materials/rootfs/" + "/".join(parts[:index]))
    marker_path = incoming / "materials" / "stage.json"
    marker_info = marker_path.lstat()
    require(stat.S_ISREG(marker_info.st_mode) and marker_info.st_uid == 0
            and stat.S_IMODE(marker_info.st_mode) == 0o600)
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    require(marker.get("schemaVersion") == "control-plane-materials/v1"
            and marker.get("targetId") == cfg["targetId"]
            and marker.get("identity", {}).get("clusterIdentity") == cfg["clusterIdentity"]
            and set(marker.get("files", [])) == expected_materials)
    observed_files = set()
    observed_materials = set()
    observed_directories = set()
    for current, directories, files in os.walk(incoming, followlinks=False):
        current_path = pathlib.Path(current)
        for name in directories:
            child = current_path / name
            child_info = child.lstat()
            require(stat.S_ISDIR(child_info.st_mode) and child_info.st_uid == 0
                    and stat.S_IMODE(child_info.st_mode) == 0o700)
            observed_directories.add(child.relative_to(incoming).as_posix())
        for name in files:
            child = current_path / name
            child_info = child.lstat()
            require(stat.S_ISREG(child_info.st_mode) and child_info.st_uid == 0
                    and stat.S_IMODE(child_info.st_mode) == 0o600 and child_info.st_nlink == 1)
            relative = child.relative_to(incoming).as_posix()
            if relative.startswith("materials/rootfs/"):
                observed_materials.add(relative.removeprefix("materials/rootfs/"))
            else:
                observed_files.add(relative)
    require(observed_files == expected_files and observed_materials == expected_materials
            and observed_directories == expected_directories)
    shutil.rmtree(incoming)
config_path = base / "kubeadm.yaml"
if config_path.exists() or config_path.is_symlink():
    config_info = config_path.lstat()
    require(stat.S_ISREG(config_info.st_mode) and config_info.st_uid == 0
            and stat.S_IMODE(config_info.st_mode) == 0o600 and config_info.st_nlink == 1)
    config_path.unlink()
print(json.dumps({"schemaVersion": cfg["schemaVersion"], "targetId": cfg["targetId"],
    "clusterIdentity": cfg["clusterIdentity"], "sensitiveStageRemoved": True},
    sort_keys=True, separators=(",", ":")))
'''


def _remote_script(manifest, verified_artifact, target, plan, archive_sha256, archive_size,
                   materials_directory):
    """Build a fixed remote program from values already validated by the C2 ports."""
    try:
        point = read_manifest(manifest)
        archive = verified_artifact.archive_manifest
        target_id = target.restore_target_id
        if (target.isolated is not True or plan.restore_target_id != target_id
                or target.data_directory != _TARGET_ROOT + target_id
                or not re.fullmatch(r"[a-f0-9]{64}", archive_sha256)
                or type(archive_size) is not int or archive_size < 1
                or materials_directory != target.data_directory + "/incoming/materials"):
            raise ValueError()
        records = {row["path"]: {"size": row["size"], "sha256": row["sha256"]}
                   for row in archive["files"]
                   if row["path"] in {
                       "var/lib/k8s-deploy/cluster.conf",
                       "etc/kubernetes/pki/ca.crt", "etc/kubernetes/pki/ca.key",
                       "etc/kubernetes/pki/front-proxy-ca.crt",
                       "etc/kubernetes/pki/front-proxy-ca.key",
                       "etc/kubernetes/pki/sa.key", "etc/kubernetes/pki/sa.pub",
                       "etc/kubernetes/pki/etcd/ca.crt", "etc/kubernetes/pki/etcd/ca.key",
                   }}
        if not {
            "etc/kubernetes/pki/ca.crt", "etc/kubernetes/pki/ca.key",
            "etc/kubernetes/pki/front-proxy-ca.crt", "etc/kubernetes/pki/front-proxy-ca.key",
            "etc/kubernetes/pki/sa.key", "etc/kubernetes/pki/sa.pub",
            "etc/kubernetes/pki/etcd/ca.crt", "etc/kubernetes/pki/etcd/ca.key",
            "var/lib/k8s-deploy/cluster.conf",
        }.issubset(records):
            raise ValueError()
        snapshot = next(row for row in archive["files"] if row["path"] == "snapshot.db")
        records["snapshot.db"] = {"size": snapshot["size"], "sha256": snapshot["sha256"]}
        etcd_config = json.loads(plan.kubeadm_documents[1])["etcd"]["local"]
        image_tagged = etcd_config["imageRepository"].rstrip("/") + "/etcd:" + etcd_config["imageTag"]
        config = {
            "schemaVersion": _STAGE_SCHEMA, "targetId": target_id,
            "base": target.data_directory, "clusterIdentity": point["clusterIdentity"],
            "nodeAddress": plan.node_address,
            "apiVIP": target.api_vip, "apiPort": int(plan.api_endpoint.rsplit(":", 1)[1]),
            "apiEndpoint": "https://" + plan.api_endpoint,
            "kubernetesVersion": plan.kubernetes_version,
            "etcdImageReference": plan.etcd_image_reference,
            "etcdTaggedImage": image_tagged,
            "etcdDataDirectory": plan.etcd_data_directory,
            "etcdRestoreArguments": list(plan.etcd_restore_arguments),
            "kubeadmConfiguration": "".join(
                "---\n" + json.dumps(json.loads(document), sort_keys=True, indent=2) + "\n"
                for document in plan.kubeadm_documents),
            "archiveSha256": archive_sha256, "archiveSize": archive_size,
            "records": records,
            "caFiles": sorted(path for path in records if path.startswith("etc/kubernetes/pki/")),
            "materialsMarker": {
                "schemaVersion": "control-plane-materials/v1",
                "archiveSha256": archive_sha256, "targetId": target_id,
                "identity": {key: archive[key] for key in ("runId", "scope", "clusterIdentity")},
                "files": sorted(records),
            },
        }
        payload = base64.b64encode(json.dumps(
            config, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).decode("ascii")
    except (AttributeError, KeyError, StopIteration, TypeError, ValueError):
        raise OperationError("ops.protection.integrity") from None
    return ("set -euo pipefail\npython3 - <<'ATLAS_CP_RESTORE_PY'\n"
            + _REMOTE.replace("@CONFIG@", payload)
            + "\nATLAS_CP_RESTORE_PY\n").encode("utf-8")


class SSHControlPlaneRestoreEngine:
    """Re-check both trust boundaries, stage validated data and run fixed C2 phases."""

    def __init__(self, ssh=None, *, source_isolation_gate=None,
                 target_preflight=None, stager=None, materializer=None):
        self.ssh = ssh or PinnedSSH()
        self.source_isolation_gate = source_isolation_gate or ControlPlaneSourceIsolationGate()
        self.target_preflight = target_preflight or ControlPlaneRestoreTargetProbe(ssh=self.ssh)
        self.stager = stager or ControlPlaneRestoreArtifactStager(self.ssh)
        self.materializer = materializer or ControlPlaneRestoreMaterializer(self.ssh)

    def _preflight(self, manifest, verified_artifact, target, plan):
        report = self.source_isolation_gate.verify(manifest)
        if (report.cluster_identity != manifest["clusterIdentity"]
                or report.api_vip != verified_artifact.source_topology.api_vip):
            raise OperationError("ops.protection.control_plane_source_isolation")
        derived = build_control_plane_restore_plan(manifest, verified_artifact, target)
        if derived != plan:
            raise OperationError("ops.protection.control_plane_config")
        self.target_preflight.inspect_target(
            target, expected_kubernetes_version=plan.kubernetes_version,
            source_topology=verified_artifact.source_topology,
            source_host_key_fingerprint=report.host_key_fingerprint,
            expected_api_port=int(plan.api_endpoint.rsplit(":", 1)[1]),
        )
        return report

    def preflight(self, manifest, verified_artifact, target, plan):
        """Perform fresh source and target checks without creating remote files."""
        read_manifest(manifest)
        if (not hasattr(verified_artifact, "archive_manifest")
                or not hasattr(verified_artifact, "source_topology")):
            raise OperationError("ops.protection.integrity")
        self._preflight(manifest, verified_artifact, target, plan)

    def restore(self, manifest, verified_artifact, target, plan):
        point = read_manifest(manifest)
        archive = verified_artifact.archive_manifest
        try:
            if (archive["clusterIdentity"] != point["clusterIdentity"]
                    or archive["scope"] != "control-plane"):
                raise OperationError("ops.protection.integrity")
            source_report = self._preflight(point, verified_artifact, target, plan)
            staged = self.stager.stage(verified_artifact, target)
            materials_directory = self.materializer.materialize(
                staged, target, verified_artifact, point,
            )
            script = _remote_script(
                point, verified_artifact, target, plan, staged.sha256, staged.size,
                materials_directory,
            )
            evidence_id = getattr(source_report, "evidence_id", None)
            if evidence_id is not None:
                recent = self.source_isolation_gate.verify(point)
                if recent.evidence_id != evidence_id:
                    raise OperationError("ops.protection.control_plane_source_isolation")
            try:
                raw = self.ssh.run_script(target, script, timeout=1800)
            except OperationError as error:
                # A lost SSH response or a non-zero remote stage can follow a
                # successful etcd/kubeadm write. Preserve the host for review.
                if error.key == "ops.protection.control_plane_config":
                    raise
                raise OperationError("ops.protection.restore_result_unknown") from None
            try:
                observed = json.loads(raw.decode("utf-8"))
            except (AttributeError, UnicodeError, ValueError, TypeError):
                raise OperationError("ops.protection.restore_result_unknown") from None
            expected = {
                "schemaVersion": _STAGE_SCHEMA, "targetId": target.restore_target_id,
                "apiEndpoint": "https://" + plan.api_endpoint,
                "clusterIdentity": point["clusterIdentity"], "status": "ready",
            }
            if observed != expected:
                raise OperationError("ops.protection.restore_result_unknown")
        except OperationError:
            raise
        except Exception:
            # Any adapter failure after the target stage may have an ambiguous
            # remote effect; the orchestrator records outcome-unknown.
            raise OperationError("ops.protection.restore_result_unknown") from None
        return ControlPlaneRestoreEngineResult(
            target.restore_target_id, "https://" + plan.api_endpoint,
        )

    def finalize(self, result, manifest, target):
        """Remove verified plaintext archive/material staging only after K1-V API proof."""
        point = read_manifest(manifest)
        if (not isinstance(result, ControlPlaneRestoreEngineResult)
                or result.restore_target_id != target.restore_target_id
                or getattr(target, "isolated", False) is not True):
            raise OperationError("ops.protection.control_plane_config")
        config = {
            "schemaVersion": _STAGE_SCHEMA,
            "targetId": target.restore_target_id,
            "clusterIdentity": point["clusterIdentity"],
            "base": target.data_directory,
        }
        payload = json.dumps(config, sort_keys=True, separators=(",", ":"))
        script = ("set -euo pipefail\npython3 - " + shlex.quote(payload)
                  + " <<'ATLAS_CP_CLEANUP_PY'\n" + _REMOTE_FINALIZE
                  + "\nATLAS_CP_CLEANUP_PY\n").encode("utf-8")
        try:
            raw = self.ssh.run_script(target, script, timeout=60)
            observed = json.loads(raw.decode("utf-8"))
        except OperationError:
            raise OperationError("ops.protection.restore_result_unknown") from None
        except (AttributeError, UnicodeError, ValueError, TypeError):
            raise OperationError("ops.protection.restore_result_unknown") from None
        expected = {"schemaVersion": _STAGE_SCHEMA, "targetId": target.restore_target_id,
                    "clusterIdentity": point["clusterIdentity"], "sensitiveStageRemoved": True}
        if observed != expected:
            raise OperationError("ops.protection.restore_result_unknown")
        digest = hashlib.sha256((point["clusterIdentity"] + "\0" + target.restore_target_id
                                 + "\0sensitive-stage-cleanup").encode()).hexdigest()[:32]
        return "cp-cleanup-" + digest
