# SPDX-License-Identifier: MIT
"""Run the generated C2 restore engine in a disposable Linux container with command doubles."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.operations.protection.control_plane_restore_engine import (
    _REMOTE_FINALIZE, _remote_script,
)
from tests.test_control_plane_restore_engine import ControlPlaneRestoreEngineTest


def parser():
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--image", default="python:3.12-slim")
    value.add_argument("--confirm", choices=("atlas-control-plane-restore-engine",))
    return value


def _make_engine_script():
    fixture = ControlPlaneRestoreEngineTest()
    fixture.setUp()
    payload = b"synthetic-verified-control-plane-archive"
    original_base = fixture.target.data_directory
    sandbox_root = "/tmp/atlas-c2-engine"
    sandbox_base = sandbox_root + original_base
    source_script = _remote_script(
        fixture.point, fixture.artifact, fixture.target, fixture.plan,
        hashlib.sha256(payload).hexdigest(), len(payload), original_base + "/incoming/materials",
    ).decode("utf-8")
    match = re.search(r'base64\.b64decode\("([A-Za-z0-9+/=]+)"\)', source_script)
    if match is None:
        raise SystemExit("generated C2 engine script has no encoded config")
    config = json.loads(base64.b64decode(match.group(1)))
    config["base"] = sandbox_base
    config["etcdDataDirectory"] = sandbox_base + "/etcd"
    config["archiveSha256"] = hashlib.sha256(payload).hexdigest()
    config["archiveSize"] = len(payload)
    config["etcdRestoreArguments"] = [
        item.replace(original_base, sandbox_base)
        for item in config["etcdRestoreArguments"]
    ]
    config["kubeadmConfiguration"] = config["kubeadmConfiguration"].replace(
        original_base + "/etcd", sandbox_base + "/etcd",
    )
    config["records"]["snapshot.db"]["size"] = 100
    for path, record in config["records"].items():
        content = b"S" * record["size"] if path == "snapshot.db" else b"M" * record["size"]
        record["sha256"] = hashlib.sha256(content).hexdigest()
    encoded = base64.b64encode(json.dumps(
        config, sort_keys=True, separators=(",", ":"),
    ).encode()).decode("ascii")
    source_script = source_script[:match.start(1)] + encoded + source_script[match.end(1):]
    source_script = source_script.replace(
        "/var/lib/atlas-kubekit/control-plane-restore",
        sandbox_root + "/var/lib/atlas-kubekit/control-plane-restore",
    ).replace("/etc/kubernetes", sandbox_root + "/etc/kubernetes")
    return fixture, payload, config, sandbox_root, source_script


def _bootstrap(config, payload, sandbox_root):
    config_json = json.dumps(config, sort_keys=True, separators=(",", ":"))
    payload_b64 = base64.b64encode(payload).decode("ascii")
    return """python3 - <<'ATLAS_C2_BOOTSTRAP'
import base64, hashlib, json, os, pathlib, stat
cfg=json.loads(@CONFIG_JSON@)
root=pathlib.Path(@SANDBOX_ROOT@)
base=pathlib.Path(cfg["base"])
incoming=base/"incoming"
rootfs=incoming/"materials"/"rootfs"
for directory in (root, base, incoming, incoming/"materials", rootfs):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
payload=base64.b64decode(@PAYLOAD_B64@)
(incoming/"payload.tar").write_bytes(payload)
os.chmod(incoming/"payload.tar",0o600)
for relative,record in cfg["records"].items():
    path=rootfs/relative
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    for parent in (path.parent, *path.parent.parents):
        if parent == rootfs.parent: break
        if parent == rootfs: continue
        if rootfs not in parent.parents: break
        os.chmod(parent,0o700)
    content=(b"S"*record["size"] if relative=="snapshot.db" else b"M"*record["size"])
    path.write_bytes(content)
    os.chmod(path,0o600)
marker=incoming/"materials"/"stage.json"
marker.write_text(json.dumps(cfg["materialsMarker"],sort_keys=True,separators=(",",":")))
os.chmod(marker,0o600)
bindir=root/"bin"
bindir.mkdir(mode=0o700,exist_ok=True)
(root/"commands.log").write_text("")
stubs={
"ip":'''#!/bin/sh\nprintf '[{"addr_info":[{"family":"inet","local":"%s"}]}]' "$NODE_ADDRESS"\n''',
"systemctl":'''#!/bin/sh\nif [ "$1" = is-active ] && [ "$3" = kubelet ]; then exit 3; fi\nexit 0\n''',
"kubeadm":'''#!/bin/sh\nprintf 'kubeadm %s\\n' "$*" >> "$ATLAS_C2_COMMAND_LOG"\nif [ "$1" = version ]; then echo "$KUBERNETES_VERSION"; exit 0; fi\nif [ "$ATLAS_C2_FAIL_PHASE" = kubeadm-bootstrap ] && [ "$1:$2:$3:$4" = init:phase:certs:all ]; then exit 42; fi\nif [ "$1" = init ] && [ "$2" = phase ]; then\n  case "$3:$4" in\n    etcd:local) mkdir -p "$KUBERNETES_ROOT/manifests"; printf 'dataDir: %s\\n' "$ETCD_DIRECTORY" > "$KUBERNETES_ROOT/manifests/etcd.yaml" ;;\n    control-plane:all) for f in kube-apiserver kube-controller-manager kube-scheduler; do : > "$KUBERNETES_ROOT/manifests/$f.yaml"; done ;;\n  esac\nfi\nexit 0\n''',
"ctr":'''#!/bin/sh\nprintf 'ctr %s\\n' "$*" >> "$ATLAS_C2_COMMAND_LOG"\ncase " $* " in\n  *" snapshot status "*) echo '{"revision":12345,"totalSize":123}'; exit 0 ;;\n  *" snapshot restore "*)\n    if [ "$ATLAS_C2_FAIL_PHASE" = etcd-snapshot-restore ]; then exit 42; fi\n    while [ "$#" -gt 0 ]; do if [ "$1" = --data-dir ]; then shift; mkdir -p "$1/member/snap"; printf restored > "$1/member/snap/db"; exit 0; fi; shift; done ;;\nesac\nexit 0\n''',
"openssl":'''#!/bin/sh\nexit 0\n''',
"curl":'''#!/bin/sh\necho ok\nexit 0\n''',
}
for name,content in stubs.items():
    path=bindir/name
    path.write_text(content)
    path.chmod(0o700)
ATLAS_C2_BOOTSTRAP
""".replace("@CONFIG_JSON@", repr(config_json)).replace(
        "@SANDBOX_ROOT@", repr(sandbox_root),
    ).replace("@PAYLOAD_B64@", repr(payload_b64))


def _finalize_script(config, sandbox_root):
    value = {
        "schemaVersion": config["schemaVersion"], "targetId": config["targetId"],
        "clusterIdentity": config["clusterIdentity"], "base": config["base"],
    }
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return (
        "python3 - " + repr(payload) + " <<'ATLAS_C2_FINALIZE'\n"
        + _REMOTE_FINALIZE + "\nATLAS_C2_FINALIZE\n"
    ).replace(
        'prefix = pathlib.Path("/var/lib/atlas-kubekit/control-plane-restore")',
        'prefix = pathlib.Path(' + repr(
            sandbox_root + "/var/lib/atlas-kubekit/control-plane-restore"
        ) + ')',
    )


def main(argv=None, *, runner=subprocess.run):
    args = parser().parse_args(argv)
    if not args.confirm:
        raise SystemExit("pass --confirm atlas-control-plane-restore-engine to run disposable simulation")
    checked = runner(["docker", "image", "inspect", args.image], check=False,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if checked.returncode:
        raise SystemExit("container image must already be available locally")
    fixture, payload, config, sandbox_root, engine_script = _make_engine_script()
    env = (
        "export PATH=" + sandbox_root + "/bin:$PATH\n"
        + "export NODE_ADDRESS=" + fixture.target.host + "\n"
        + "export API_VIP=" + fixture.target.api_vip + "\n"
        + "export KUBERNETES_VERSION=" + fixture.plan.kubernetes_version + "\n"
        + "export KUBERNETES_ROOT=" + sandbox_root + "/etc/kubernetes\n"
        + "export ETCD_DIRECTORY=" + config["etcdDataDirectory"] + "\n"
        + "export ATLAS_C2_COMMAND_LOG=" + sandbox_root + "/commands.log\n"
    )
    result = runner(
        ["docker", "run", "--rm", "-i", "--network", "none", args.image, "/bin/bash", "-s"],
        input=(_bootstrap(config, payload, sandbox_root) + env + engine_script
               + _finalize_script(config, sandbox_root)).encode("utf-8"),
        check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    expected = {
        "schemaVersion": config["schemaVersion"], "targetId": config["targetId"],
        "apiEndpoint": config["apiEndpoint"], "clusterIdentity": config["clusterIdentity"],
        "status": "ready",
    }
    try:
        output = [json.loads(line) for line in result.stdout.decode("utf-8").splitlines()]
    except (UnicodeError, ValueError):
        output = []
    if (result.returncode or len(output) != 2 or output[0] != expected
            or output[1] != {
                "schemaVersion": config["schemaVersion"], "targetId": config["targetId"],
                "clusterIdentity": config["clusterIdentity"], "sensitiveStageRemoved": True,
            }):
        diagnostic = ("exit=" + str(result.returncode) + " stdout="
                      + result.stdout.decode("utf-8", "replace")[-1000:]
                      + " stderr=" + result.stderr.decode("utf-8", "replace")[-1000:])
        raise SystemExit("C2 restore engine simulation failed: " + diagnostic)

    for failure_phase, expected_phase, target_started in (
        ("etcd-snapshot-restore", "etcd-snapshot-restore", False),
        ("kubeadm-bootstrap", "kubeadm-bootstrap", True),
    ):
        fixture, payload, config, sandbox_root, engine_script = _make_engine_script()
        engine_script = engine_script.replace(
            "set -euo pipefail\n", "set +e\n", 1,
        )
        env = (
            "export PATH=" + sandbox_root + "/bin:$PATH\n"
            + "export NODE_ADDRESS=" + fixture.target.host + "\n"
            + "export API_VIP=" + fixture.target.api_vip + "\n"
            + "export KUBERNETES_VERSION=" + fixture.plan.kubernetes_version + "\n"
            + "export KUBERNETES_ROOT=" + sandbox_root + "/etc/kubernetes\n"
            + "export ETCD_DIRECTORY=" + config["etcdDataDirectory"] + "\n"
            + "export ATLAS_C2_COMMAND_LOG=" + sandbox_root + "/commands.log\n"
            + "export ATLAS_C2_FAIL_PHASE=" + failure_phase + "\n"
        )
        base = Path(config["base"])
        inspection = """python3 - <<'ATLAS_C2_FAILURE_INSPECT'
import json, pathlib, sys
base=pathlib.Path(@BASE@)
target=pathlib.Path(@TARGET@)
state=json.loads((base/"engine-state.json").read_text())
state_before=json.loads(sys.argv[3])
log_size_before=int(sys.argv[4])
log_size_after=pathlib.Path(@LOG@).stat().st_size
print(json.dumps({"firstExit":int(sys.argv[1]),"retryExit":int(sys.argv[2]),
 "state":state,"stateUnchanged":state==state_before,
 "noRetryCommands":log_size_after==log_size_before,
 "stagedPayload":(base/"incoming"/"payload.tar").is_file(),
 "sensitiveMaterialRetained":(base/"incoming"/"materials"/"rootfs"/"etc/kubernetes/pki/ca.key").is_file(),
 "targetPkiExists":(target/"pki").exists()},sort_keys=True))
ATLAS_C2_FAILURE_INSPECT
""".replace("@BASE@", repr(str(base))).replace(
            "@TARGET@", repr(sandbox_root + "/etc/kubernetes"),
        ).replace("@LOG@", repr(sandbox_root + "/commands.log"))
        retry_script = engine_script
        inspection = inspection.replace(
            "python3 - <<'ATLAS_C2_FAILURE_INSPECT'\n",
            "python3 - \"$first_status\" \"$retry_status\" \"$state_before\" \"$log_size_before\" <<'ATLAS_C2_FAILURE_INSPECT'\n",
        )
        failed = runner(
            ["docker", "run", "--rm", "-i", "--network", "none", args.image, "/bin/bash", "-s"],
            input=(_bootstrap(config, payload, sandbox_root) + env + "set +e\n"
                   + engine_script + "first_status=$?\n"
                   + "state_before=$(cat " + repr(str(base / "engine-state.json")) + ")\n"
                   + "log_size_before=$(wc -c < " + repr(sandbox_root + "/commands.log") + ")\n"
                   + retry_script + "retry_status=$?\n" + inspection).encode("utf-8"),
            check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            lines = failed.stdout.decode("utf-8").splitlines()
            report = json.loads(lines[-1])
        except (UnicodeError, ValueError, IndexError):
            diagnostic = ("phase=" + failure_phase + " exit=" + str(failed.returncode)
                          + " stdout=" + failed.stdout.decode("utf-8", "replace")[-1000:]
                          + " stderr=" + failed.stderr.decode("utf-8", "replace")[-1000:])
            raise SystemExit("C2 failure simulation produced no structured state report: "
                             + diagnostic) from None
        state = report.get("state", {})
        if (failed.returncode or report.get("firstExit") == 0 or report.get("retryExit") == 0
                or state.get("phase") != expected_phase or state.get("state") != "running"
                or not report.get("stateUnchanged") or not report.get("noRetryCommands")
                or not report.get("stagedPayload")
                or report.get("targetPkiExists") is not target_started
                or report.get("sensitiveMaterialRetained") is not True):
            diagnostic = ("phase=" + failure_phase + " exit=" + str(failed.returncode)
                          + " stdout=" + failed.stdout.decode("utf-8", "replace")[-1000:]
                          + " stderr=" + failed.stderr.decode("utf-8", "replace")[-1000:])
            raise SystemExit("C2 failure preservation simulation failed: " + diagnostic)

    print("remote-script-generated-and-parsed; Linux root success, failure checkpoint preservation, and sensitive-stage cleanup passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
