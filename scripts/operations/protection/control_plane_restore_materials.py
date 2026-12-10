# SPDX-License-Identifier: MIT
"""Safely materialize authenticated C2 bootstrap inputs in the fixed target stage."""
import json
import re
import shlex

from ..models import OperationError
from .identity import public_id


_TARGET_ROOT = "/var/lib/atlas-kubekit/control-plane-restore/"
_MATERIAL_PATHS = frozenset((
    "var/lib/k8s-deploy/cluster.conf",
    "etc/kubernetes/pki/ca.crt",
    "etc/kubernetes/pki/ca.key",
    "etc/kubernetes/pki/front-proxy-ca.crt",
    "etc/kubernetes/pki/front-proxy-ca.key",
    "etc/kubernetes/pki/sa.key",
    "etc/kubernetes/pki/sa.pub",
    "etc/kubernetes/pki/etcd/ca.crt",
    "etc/kubernetes/pki/etcd/ca.key",
))


_REMOTE = r'''import hashlib, json, os, pathlib, re, shutil, stat, sys, tarfile, tempfile
base, target_id, expected_hash, contract_json = sys.argv[1:]
prefix = __TARGET_ROOT__
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", target_id) or base != prefix + target_id or not re.fullmatch(r"[a-f0-9]{64}", expected_hash): raise SystemExit(2)
contract = json.loads(contract_json)
incoming = pathlib.Path(base) / "incoming"
archive_path = incoming / "payload.tar"
for path in (pathlib.Path(base), incoming):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700: raise SystemExit(3)
info = archive_path.lstat()
if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600: raise SystemExit(3)
digest = hashlib.sha256()
with archive_path.open("rb") as stream:
    for block in iter(lambda: stream.read(1024 * 1024), b""): digest.update(block)
if digest.hexdigest() != expected_hash: raise SystemExit(4)
required = set(contract["records"])
if not required or "snapshot.db" not in required: raise SystemExit(5)
members = {}
total_size = 0
with tarfile.open(archive_path, "r:") as archive:
    for member in archive:
        name = pathlib.PurePosixPath(member.name)
        total_size += member.size
        if (len(members) >= 50002 or total_size > 4 * 1024**3 or name.is_absolute()
                or ".." in name.parts or member.name in members or not member.isfile()
                or member.size < 0): raise SystemExit(6)
        members[member.name] = member
    metadata = members.get("manifest.json")
    if metadata is None or metadata.size > 1024 * 1024: raise SystemExit(7)
    raw = archive.extractfile(metadata).read(metadata.size + 1)
    embedded = json.loads(raw.decode("utf-8"))
    if any(embedded.get(key) != value for key, value in contract["identity"].items()): raise SystemExit(8)
    embedded_records = {row.get("path"): row for row in embedded.get("files", []) if isinstance(row, dict)}
    if required - set(embedded_records): raise SystemExit(9)
    sources = {}
    for path, record in contract["records"].items():
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", path) or ".." in pathlib.PurePosixPath(path).parts: raise SystemExit(10)
        row = embedded_records[path]
        if any(row.get(field) != record.get(field) for field in ("size", "sha256")): raise SystemExit(11)
        member = members.get("snapshot.db" if path == "snapshot.db" else "payload/" + path)
        if member is None or member.size != record["size"] or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"]): raise SystemExit(12)
        digest = hashlib.sha256()
        size = 0
        with archive.extractfile(member) as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                size += len(block); digest.update(block)
        if size != member.size or digest.hexdigest() != record["sha256"]: raise SystemExit(13)
        sources[path] = {"member": member.name, "size": size, "sha256": digest.hexdigest()}
final = incoming / "materials"
marker = {"schemaVersion": "control-plane-materials/v1", "archiveSha256": expected_hash, "targetId": target_id, "identity": contract["identity"], "files": sorted(required)}
if final.exists() or final.is_symlink():
    info = final.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700: raise SystemExit(14)
    marker_path = final / "stage.json"
    marker_info = marker_path.lstat()
    if (not stat.S_ISREG(marker_info.st_mode) or marker_info.st_uid != os.geteuid()
            or stat.S_IMODE(marker_info.st_mode) != 0o600 or marker_info.st_size > 65536
            or json.loads(marker_path.read_text()) != marker): raise SystemExit(15)
    rootfs = final / "rootfs"
    root_info = rootfs.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.geteuid() or stat.S_IMODE(root_info.st_mode) != 0o700: raise SystemExit(16)
    expected_files = {"stage.json"} | {"rootfs/" + path for path in sources}
    observed_files = set()
    for current, directories, files in os.walk(final, followlinks=False):
        current_path = pathlib.Path(current)
        for directory in directories:
            directory_path = current_path / directory
            directory_info = directory_path.lstat()
            if (not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != os.geteuid()
                    or stat.S_IMODE(directory_info.st_mode) != 0o700): raise SystemExit(16)
        for filename in files:
            file_path = current_path / filename
            file_info = file_path.lstat()
            if (not stat.S_ISREG(file_info.st_mode) or file_info.st_uid != os.geteuid()
                    or stat.S_IMODE(file_info.st_mode) != 0o600): raise SystemExit(16)
            observed_files.add(file_path.relative_to(final).as_posix())
    if observed_files != expected_files: raise SystemExit(16)
    for path, record in sources.items():
        destination = rootfs / path
        parent = destination.parent
        while parent != rootfs:
            parent_info = parent.lstat()
            if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.geteuid() or stat.S_IMODE(parent_info.st_mode) != 0o700: raise SystemExit(16)
            parent = parent.parent
        info = destination.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != record["size"]: raise SystemExit(16)
        digest = hashlib.sha256()
        with destination.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""): digest.update(block)
        if digest.hexdigest() != record["sha256"]: raise SystemExit(16)
else:
    temporary = pathlib.Path(tempfile.mkdtemp(prefix=".materials-", dir=incoming))
    os.chmod(temporary, 0o700)
    try:
        rootfs = temporary / "rootfs"
        rootfs.mkdir(mode=0o700)
        with tarfile.open(archive_path, "r:") as archive:
            for path, record in sources.items():
                destination = rootfs / path
                parent = rootfs
                for part in pathlib.PurePosixPath(path).parts[:-1]:
                    parent = parent / part
                    try: parent.mkdir(mode=0o700)
                    except FileExistsError: pass
                    os.chmod(parent, 0o700)
                member = archive.getmember(record["member"])
                descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                digest = hashlib.sha256()
                size = 0
                try:
                    with os.fdopen(descriptor, "wb") as output, archive.extractfile(member) as source:
                        for block in iter(lambda: source.read(1024 * 1024), b""):
                            size += len(block); digest.update(block); output.write(block)
                        output.flush(); os.fsync(output.fileno())
                    if size != record["size"] or digest.hexdigest() != record["sha256"]: raise SystemExit(17)
                except BaseException:
                    try: destination.unlink()
                    except OSError: pass
                    raise
        descriptor = os.open(temporary / "stage.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(marker, stream, sort_keys=True, separators=(",", ":")); stream.flush(); os.fsync(stream.fileno())
        directory_fd = os.open(incoming, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd); os.rename(temporary, final); os.fsync(directory_fd)
        finally: os.close(directory_fd)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True); raise
print(json.dumps({"schemaVersion": "control-plane-materials/v1", "targetId": target_id, "archiveSha256": expected_hash, "fileCount": len(sources)}, sort_keys=True))
'''


def _script(base, target_id, archive_hash, contract):
    args = [base, target_id, archive_hash,
            json.dumps(contract, sort_keys=True, separators=(",", ":"))]
    body = _REMOTE.replace("__TARGET_ROOT__", repr(_TARGET_ROOT))
    return ("set -euo pipefail\npython3 - {} <<'ATLAS_CP_MATERIALS_PY'\n{}\nATLAS_CP_MATERIALS_PY\n".format(
        " ".join(shlex.quote(item) for item in args), body,
    )).encode("utf-8")


class ControlPlaneRestoreMaterializer:
    """Extract only hash-verified kubeadm roots and etcd snapshot under incoming/."""

    def __init__(self, ssh):
        self.ssh = ssh

    def materialize(self, staged_artifact, target, verified_artifact, manifest):
        target_id = getattr(target, "restore_target_id", None)
        public_id(target_id)
        base = _TARGET_ROOT + target_id
        if (getattr(target, "isolated", False) is not True
                or getattr(target, "data_directory", None) != base):
            raise OperationError("ops.protection.control_plane_config")
        try:
            if (staged_artifact.path != base + "/incoming/payload.tar"
                    or not re.fullmatch(r"[a-f0-9]{64}", staged_artifact.sha256)
                    or type(staged_artifact.size) is not int or staged_artifact.size < 1):
                raise ValueError()
            archive_manifest = verified_artifact.archive_manifest
            identity = {key: archive_manifest[key] for key in ("runId", "scope", "clusterIdentity")}
            if (identity["scope"] != "control-plane"
                    or identity["clusterIdentity"] != manifest["clusterIdentity"]):
                raise ValueError()
            records = {row["path"]: {"size": row["size"], "sha256": row["sha256"]}
                       for row in archive_manifest["files"]
                       if row["path"] in _MATERIAL_PATHS or row["path"] == "snapshot.db"}
            if not _MATERIAL_PATHS.issubset(records) or "snapshot.db" not in records:
                raise ValueError()
            contract = {"identity": identity, "records": records}
        except (AttributeError, KeyError, TypeError, ValueError):
            raise OperationError("ops.protection.integrity") from None
        output = self.ssh.run_script(
            target, _script(base, target_id, staged_artifact.sha256, contract), timeout=1800,
        )
        try:
            result = json.loads(output.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise OperationError("ops.protection.integrity") from None
        expected = {"schemaVersion": "control-plane-materials/v1", "targetId": target_id,
                    "archiveSha256": staged_artifact.sha256, "fileCount": len(records)}
        if result != expected:
            raise OperationError("ops.protection.integrity")
        return base + "/incoming/materials"
