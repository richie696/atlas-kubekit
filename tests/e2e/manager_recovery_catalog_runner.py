#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run the shipped 06 recovery-point commands on the disconnected manager VM."""
import argparse
import hashlib
import json
import os
import pty
import select
import signal
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import shutil
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))


def run_cli(cli, arguments, env, secret_values):
    result = subprocess.run([str(cli), "--lang", "en", *arguments],
                            stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, env=env, check=False, timeout=90)
    output = result.stdout + result.stderr
    if result.returncode != 0 or any(secret and secret in output for secret in secret_values):
        raise RuntimeError("06-cli-command-failed-or-secret-leaked")
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError):
        raise RuntimeError("06-cli-did-not-return-json") from None


def run_expected_failure(cli, arguments, env, secret_values, expected_message,
                         output_directory):
    result = subprocess.run(
        [str(cli), "--lang", "en", "--output-dir", str(output_directory), *arguments],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env,
        check=False, timeout=90,
    )
    output = result.stdout + result.stderr
    if (result.returncode == 0 or expected_message not in result.stderr
            or any(secret and secret in output for secret in secret_values)):
        raise RuntimeError("06-cli-failure-classification-mismatch")
    return result.stderr


def decrypt_verified_artifact(identity_file, ciphertext_file, expected_sha256,
                              command_runner=subprocess.run):
    """Decrypt the fetched fixture using a private, out-of-band recovery identity."""
    identity = Path(identity_file)
    ciphertext = Path(ciphertext_file)
    if (identity.is_symlink() or not identity.is_file()
            or stat.S_IMODE(identity.stat().st_mode) != 0o600
            or stat.S_IMODE(identity.parent.stat().st_mode) != 0o700):
        raise RuntimeError("recovery-identity-file-is-not-private")
    if ciphertext.is_symlink() or not ciphertext.is_file():
        raise RuntimeError("recovery-ciphertext-file-is-invalid")
    result = command_runner(
        ["age", "--decrypt", "--identity", str(identity), str(ciphertext)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=False, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError("recovery-artifact-decryption-failed")
    payload_sha256 = hashlib.sha256(result.stdout).hexdigest()
    if payload_sha256 != expected_sha256:
        raise RuntimeError("recovery-artifact-plaintext-checksum-mismatch")
    return payload_sha256


def run_interactive_menu(cli, env, secret_values, cluster_identity, point_id,
                         object_id, object_name, destination):
    """Drive the shipped 06 terminal menus over a PTY and return list/fetch JSON."""
    from scripts.operations.navigation import GROUPS

    group_index = next(
        (index for index, (name, _) in enumerate(GROUPS, 1) if name == "backup"),
        None,
    )
    actions = next((actions for name, actions in GROUPS if name == "backup"), ())
    list_index = next(
        (index for index, action in enumerate(actions, 1)
         if action == "recovery-points-list"),
        None,
    )
    fetch_index = next(
        (index for index, action in enumerate(actions, 1)
         if action == "recovery-point-fetch"),
        None,
    )
    if None in (group_index, list_index, fetch_index):
        raise RuntimeError("06-recovery-actions-missing-from-menu")
    answers = (
        str(group_index), str(list_index), cluster_identity, "4", object_id, "-",
        object_name, "-", str(group_index), str(fetch_index), cluster_identity,
        point_id, str(destination), "0",
    )
    child, terminal = pty.fork()
    if child == 0:
        os.execve(str(cli), [str(cli), "--lang", "en"], env)

    output = bytearray()
    payloads = []
    deadline = time.monotonic() + 90
    try:
        # The PTY is canonical; every answer is a separate line, and the complete
        # sequence is small enough to fit before the child consumes its first prompt.
        os.write(terminal, ("\n".join(answers) + "\n").encode("utf-8"))
        while time.monotonic() < deadline:
            ready, _, _ = select.select([terminal], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(terminal, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                output.extend(chunk)
            result = os.waitpid(child, os.WNOHANG)
            if result[0] == child:
                child = 0
                break
        else:
            raise RuntimeError("06-interactive-menu-timeout")
        if child:
            _, status = os.waitpid(child, 0)
            child = 0
        else:
            status = result[1]
    finally:
        if child:
            os.kill(child, signal.SIGTERM)
            os.waitpid(child, 0)
        os.close(terminal)

    text = output.decode("utf-8", errors="replace")
    if any(secret and secret in text for secret in secret_values):
        raise RuntimeError("06-interactive-menu-secret-leaked")
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
        raise RuntimeError("06-interactive-menu-failed")

    decoder = json.JSONDecoder()
    for offset, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[offset:])
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("schemaVersion") in (
                "recovery-point-preview/v1beta1", "recovery-point-fetch/v1beta1"):
            payloads.append(value)
    listing = next((item for item in payloads
                    if item.get("schemaVersion") == "recovery-point-preview/v1beta1"), None)
    fetching = next((item for item in payloads
                     if item.get("schemaVersion") == "recovery-point-fetch/v1beta1"), None)
    if listing is None or fetching is None:
        raise RuntimeError("06-interactive-menu-did-not-return-list-and-fetch")
    points = listing.get("recoveryPoints", [])
    if (listing.get("count") != 1 or len(points) != 1
            or points[0].get("clusterIdentity") != cluster_identity
            or points[0].get("objectId") != object_id
            or points[0].get("objectName") != object_name
            or points[0].get("recoveryPointId") != point_id
            or points[0].get("targetId") != "e0-rustfs"
            or points[0].get("restoreLocation") != "new-isolated-target"
            or points[0].get("availability") != "present-size-matches-unverified"
            or points[0].get("requiredCredentialRef") is None
            or fetching.get("clusterIdentity") != cluster_identity
            or fetching.get("recoveryPointId") != point_id
            or fetching.get("integrity") != "sha256-and-size-verified"):
        raise RuntimeError("06-interactive-menu-result-mismatch")
    return listing, fetching


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--cluster-identity", required=True)
    parser.add_argument("--recovery-point-id", required=True)
    parser.add_argument("--object-id", required=True)
    parser.add_argument("--object-name", required=True)
    parser.add_argument("--artifact-sha256", required=True)
    parser.add_argument("--artifact-size", type=int, required=True)
    parser.add_argument("--plaintext-sha256", required=True)
    parser.add_argument("--identity-file", required=True)
    parser.add_argument("--s3-config-stdin", action="store_true")
    args = parser.parse_args()

    if args.s3_config_stdin:
        config = json.load(sys.stdin)
        env_names = {
            "endpoint": "ATLAS_S3_ENDPOINT",
            "bucket": "ATLAS_S3_BUCKET",
            "accessKey": "ATLAS_S3_ACCESS_KEY",
            "secretKey": "ATLAS_S3_SECRET_KEY",
            "targetId": "ATLAS_S3_TARGET_ID",
            "region": "ATLAS_S3_REGION",
            "sessionToken": "ATLAS_S3_SESSION_TOKEN",
        }
        for key, name in env_names.items():
            value = config.get(key)
            if value is not None:
                if not isinstance(value, str) or "\x00" in value:
                    raise RuntimeError("s3-config-invalid")
                os.environ[name] = value
        if config.get("insecureLabHttp") is True:
            os.environ["ATLAS_S3_INSECURE_LAB_HTTP"] = "1"

    home = Path.home()
    if (os.environ.get("KUBECONFIG")
            or Path("/etc/kubernetes/admin.conf").exists()
            or (home / ".kube/config").exists()):
        raise RuntimeError("manager-has-a-kubeconfig")
    if any(not os.environ.get(name) for name in (
        "ATLAS_S3_ENDPOINT", "ATLAS_S3_BUCKET", "ATLAS_S3_ACCESS_KEY",
        "ATLAS_S3_SECRET_KEY", "ATLAS_S3_TARGET_ID",
    )):
        raise RuntimeError("s3-config-missing")
    env = os.environ.copy()
    secret_values = (env["ATLAS_S3_ACCESS_KEY"], env["ATLAS_S3_SECRET_KEY"],
                     env.get("ATLAS_S3_SESSION_TOKEN", ""))
    cli = Path(args.cli).resolve(strict=True)
    if not cli.is_file() or cli.is_symlink():
        raise RuntimeError("06-cli-path-invalid")

    listing = run_cli(cli, [
        "--recovery-points-list", "--recovery-cluster-identity", args.cluster_identity,
        "--recovery-object-kind", "postgresql", "--recovery-object-id", args.object_id,
        "--recovery-object-name", args.object_name,
    ], env, secret_values)
    points = listing.get("recoveryPoints", [])
    if (listing.get("schemaVersion") != "recovery-point-preview/v1beta1"
            or listing.get("count") != 1 or len(points) != 1):
        raise RuntimeError("06-cli-list-did-not-isolate-the-selected-cluster")
    point = points[0]
    if (point.get("recoveryPointId") != args.recovery_point_id
            or point.get("clusterIdentity") != args.cluster_identity
            or point.get("objectId") != args.object_id
            or point.get("targetId") != "e0-rustfs"
            or point.get("restoreLocation") != "new-isolated-target"
            or point.get("availability") != "present-size-matches-unverified"
            or point.get("requiredCredentialRef") is None):
        raise RuntimeError("06-cli-list-preview-mismatch")

    output_directory = Path(tempfile.mkdtemp(prefix="atlas-e0-manager-fetch-",
                                             dir=cli.parent))
    os.chmod(output_directory, 0o700)
    try:
        destination = output_directory / "manager-recovery.tar.age"
        fetched = run_cli(cli, [
            "--recovery-point-fetch", "--recovery-cluster-identity", args.cluster_identity,
            "--recovery-point-id", args.recovery_point_id,
            "--recovery-destination", str(destination),
        ], env, secret_values)
        if not destination.is_file() or destination.is_symlink():
            raise RuntimeError("06-cli-fetch-destination-missing-or-unsafe")
        mode = stat.S_IMODE(destination.stat().st_mode)
        size = destination.stat().st_size
        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        if (fetched.get("schemaVersion") != "recovery-point-fetch/v1beta1"
                or fetched.get("recoveryPointId") != args.recovery_point_id
                or fetched.get("integrity") != "sha256-and-size-verified"
                or digest != args.artifact_sha256
                or size != args.artifact_size
                or mode != 0o600):
            raise RuntimeError("06-cli-fetch-integrity-or-permissions-mismatch")
        decrypted_sha256 = decrypt_verified_artifact(
            args.identity_file, destination, args.plaintext_sha256,
        )

        menu_destination = output_directory / "manager-menu-recovery.tar.age"
        menu_listing, menu_fetch = run_interactive_menu(
            cli, env, secret_values, args.cluster_identity, args.recovery_point_id,
            args.object_id, args.object_name, menu_destination,
        )
        if (not menu_destination.is_file() or menu_destination.is_symlink()
                or stat.S_IMODE(menu_destination.stat().st_mode) != 0o600
                or menu_destination.stat().st_size != args.artifact_size
                or hashlib.sha256(menu_destination.read_bytes()).hexdigest() != args.artifact_sha256):
            raise RuntimeError("06-interactive-menu-fetch-integrity-or-permissions-mismatch")
        menu_mode = stat.S_IMODE(menu_destination.stat().st_mode)

        bad_credentials = dict(env)
        bad_credentials["ATLAS_S3_ACCESS_KEY"] = "invalid-e0-manager-credential"
        run_expected_failure(cli, [
            "--recovery-points-list", "--recovery-cluster-identity", args.cluster_identity,
        ], bad_credentials, secret_values,
            "The S3 target rejected the configured credentials.", output_directory)

        from scripts.operations.protection.s3_store import S3Config, S3Store
        store = S3Store(S3Config.from_env(env))
        prefix = "/".join((args.cluster_identity, point["policyId"], args.recovery_point_id)) + "/"
        objects, continuation = store.list(prefix)
        while continuation:
            page, continuation = store.list(prefix, continuation)
            objects += page
        artifact_keys = [item.key for item in objects if item.key.endswith(".age")]
        if len(artifact_keys) != 1:
            raise RuntimeError("manager-fixture-artifact-not-unique")
        artifact_key = artifact_keys[0]
        original_artifact = store.get(artifact_key)
        store.put_bytes(artifact_key, b"x" * len(original_artifact))
        corrupt_destination = output_directory / "corrupt-recovery.age"
        run_expected_failure(cli, [
            "--recovery-point-fetch", "--recovery-cluster-identity", args.cluster_identity,
            "--recovery-point-id", args.recovery_point_id,
            "--recovery-destination", str(corrupt_destination),
        ], env, secret_values,
            "The encrypted artifact size or SHA-256 does not match the recovery-point manifest.",
            output_directory)
        if corrupt_destination.exists() or corrupt_destination.is_symlink():
            raise RuntimeError("corrupt-manager-fetch-left-a-destination")
    finally:
        shutil.rmtree(output_directory, ignore_errors=True)
    print(json.dumps({
        "result": "passed",
        "managerHasSourceKubeconfig": False,
        "listCount": listing["count"],
        "recoveryPointId": args.recovery_point_id,
        "availability": point["availability"],
        "fetchIntegrity": fetched["integrity"],
        "artifactSha256": digest,
        "artifactBytes": size,
        "artifactMode": oct(mode),
        "decryptedPayloadSha256": decrypted_sha256,
        "interactiveMenuListCount": menu_listing["count"],
        "interactiveMenuFetchIntegrity": menu_fetch["integrity"],
        "interactiveMenuArtifactMode": oct(menu_mode),
    }, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        message = (error.args[0] if isinstance(error, RuntimeError) else
                   "file-not-found:" + str(error.filename) if isinstance(error, FileNotFoundError) else
                   type(error).__name__)
        print("[FAIL] " + message, file=sys.stderr)
        raise SystemExit(1)
