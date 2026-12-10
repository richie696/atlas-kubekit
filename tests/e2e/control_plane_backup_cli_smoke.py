#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise the legacy 06 control-plane backup and verify CLI on cp1."""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_HOST = "cp1"
EXPECTED_ADDRESS = "10.20.1.23"


def checked(command, *, env, stage, timeout=600):
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode not in (0, 2):
        # CLI output is deliberately not forwarded because host errors may carry private data.
        error_key = "unclassified"
        try:
            output_dir = Path(command[command.index("--output-dir") + 1])
            reports = list(output_dir.glob("*/report.json"))
            if len(reports) == 1:
                findings = json.loads(reports[0].read_text(encoding="utf-8")).get("findings", [])
                if findings:
                    candidate = findings[0].get("message_key", "")
                    if re.fullmatch(r"ops\.[a-z0-9_.-]{1,100}", candidate):
                        error_key = candidate
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass
        entries = ""
        try:
            names = sorted(path.name for path in output_dir.iterdir())[:5]
            entries = "-entries-" + "-".join(names)
        except (OSError, UnboundLocalError):
            pass
        error_lines = (result.stderr or "").splitlines()
        diagnostic = error_lines[-1].strip() if error_lines else ""
        diagnostic = re.sub(r"age1[0-9a-z]{20,150}", "<recipient>", diagnostic)
        diagnostic = re.sub(r"/tmp/atlas-kubekit-cp-cli-e2e\.[A-Za-z0-9.]+", "<temporary-path>", diagnostic)
        diagnostic = re.sub(r"/tmp/atlas-cp-cli-e2e\.[A-Za-z0-9.]+", "<temporary-path>", diagnostic)
        diagnostic = diagnostic[:220]
        raise RuntimeError(
            "legacy-cli-command-failed:" + stage + ":rc" + str(result.returncode)
            + ":" + error_key + entries + (":" + diagnostic if diagnostic else "")
        )
    return result.stdout


def main():
    if os.geteuid() != 0:
        raise RuntimeError("root-required")
    if platform.node().split(".")[0] != EXPECTED_HOST:
        raise RuntimeError("unexpected-host")
    result = subprocess.run(
        ["hostname", "-I"], stdin=subprocess.DEVNULL, capture_output=True,
        text=True, check=False,
    )
    if result.returncode != 0 or EXPECTED_ADDRESS not in result.stdout.split():
        raise RuntimeError("unexpected-host-address")
    if not shutil.which("age-keygen"):
        raise RuntimeError("age-keygen-unavailable")

    env = dict(os.environ)
    env["ATLAS_LANG"] = "en"
    cli = ["bash", str(REPO_ROOT / "06-maintain-cluster.sh")]
    with tempfile.TemporaryDirectory(prefix="atlas-cp-cli-e2e.") as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        output = root / "backup-output"
        verify_output = root / "verify-output"
        identity = root / "age-identity.txt"
        keygen = subprocess.run(
            ["age-keygen", "-o", str(identity)], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if keygen.returncode != 0 or not identity.is_file() or identity.is_symlink():
            raise RuntimeError("ephemeral-key-generation-failed")
        identity.chmod(0o600)
        recipient_result = subprocess.run(
            ["age-keygen", "-y", str(identity)], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False,
        )
        recipient = recipient_result.stdout.strip()
        if recipient_result.returncode != 0 or not re.fullmatch(r"age1[0-9a-z]{20,150}", recipient):
            raise RuntimeError("ephemeral-recipient-validation-failed")

        checked(
            cli + ["--lang", "en", "--backup-create", "--scope", "control-plane",
                   "--output-dir", str(output), "--recipient", recipient, "--confirm", "BACKUP"],
            env=env, stage="create",
        )
        manifests = list(output.glob("backup-*/backup.json"))
        if len(manifests) != 1:
            raise RuntimeError("expected-one-legacy-backup")
        envelope_path = manifests[0]
        envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
        artifact = envelope_path.parent / envelope["payload"]["name"]
        if (
            envelope.get("scope") != "control-plane"
            or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{12}", envelope.get("runId", ""))
            or not artifact.is_file()
            or artifact.is_symlink()
            or artifact.stat().st_size != envelope["payload"].get("size")
        ):
            raise RuntimeError("legacy-backup-envelope-invalid")
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        if digest != envelope["payload"].get("sha256"):
            raise RuntimeError("legacy-backup-artifact-digest-mismatch")

        checked(
            cli + ["--lang", "en", "--backup-verify", "--backup", str(envelope_path.parent),
                   "--identity", str(identity), "--output-dir", str(verify_output)],
            env=env, stage="verify",
        )
        reports = list(verify_output.glob("*/report.json"))
        create_reports = list(output.glob("*/report.json"))
        if len(reports) != 1 or len(create_reports) != 1:
            raise RuntimeError("expected-one-cli-report-per-operation")
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        create_report = json.loads(create_reports[0].read_text(encoding="utf-8"))
        checks = {item.get("check"): item.get("status") for item in report.get("findings", [])}
        create_checks = {item.get("check"): item.get("status") for item in create_report.get("findings", [])}
        if (
            report.get("operation") != "backup-verify"
            or report.get("result") != "attention"
            or checks.get("backup-integrity") != "PASS"
            or create_report.get("operation") != "backup-create"
            or create_report.get("result") != "attention"
            or create_report.get("planExecution") != "completed"
            or create_checks.get("backup-created") != "PASS"
        ):
            raise RuntimeError("legacy-backup-verification-failed")
        result = {
            "result": "passed",
            "scope": "control-plane",
            "runId": envelope["runId"],
            "clusterIdentity": envelope.get("clusterIdentity"),
            "artifactBytes": artifact.stat().st_size,
            "artifactSha256": digest,
            "decryptedVerification": "passed",
            "temporaryArtifactsRemoved": True,
        }
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        safe_reason = str(error)
        if len(safe_reason) > 480:
            safe_reason = "legacy-control-plane-backup-cli-smoke-failed"
        print(json.dumps(safe_reason, ensure_ascii=True), file=sys.stderr)
        raise SystemExit(1)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print("legacy-control-plane-backup-cli-smoke-failed:" + type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
