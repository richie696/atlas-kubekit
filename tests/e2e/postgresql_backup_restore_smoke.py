#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Isolated PostgreSQL 16 D1/D2 acceptance using only Atlas-owned Docker resources."""
import argparse
import contextlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _run(command, *, timeout=120, check=True, input_text=None, env=None):
    result = subprocess.run(command, input=input_text, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=timeout, check=False, env=env)
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise RuntimeError(f"isolated PostgreSQL smoke command failed ({result.returncode}): {detail}")
    return result


def _write_secret(path, value):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(value)


def _request_source_isolation(request_directory, confirmation_file, *, timeout=90,
                              sleep_fn=time.sleep, monotonic_fn=time.monotonic):
    """Request host-orchestrated source isolation and await its read-only confirmation."""
    request_directory = Path(request_directory)
    confirmation_file = Path(confirmation_file)
    if (request_directory.name != "e1-request"
            or confirmation_file.name != "e1-confirmed"
            or request_directory.is_symlink() or not request_directory.is_dir()
            or confirmation_file.is_symlink() or not confirmation_file.is_file()):
        raise RuntimeError("E1 source-isolation control files are not the registered private mounts")
    _write_secret(request_directory / "requested", "stop-this-e2e-source-before-restore\n")
    deadline = monotonic_fn() + timeout
    while monotonic_fn() < deadline:
        if confirmation_file.read_text(encoding="utf-8") == "source-stopped-and-unreachable\n":
            return
        sleep_fn(0.2)
    raise RuntimeError("timed out waiting for host to isolate the E1 PostgreSQL source")


def _run_with_source_isolation(command, *, source_container_name, runner_name,
                               request_directory, confirmation_file, timeout=300,
                               popen_factory=subprocess.Popen, run_fn=_run,
                               sleep_fn=time.sleep, monotonic_fn=time.monotonic):
    """Stop only this run's disposable source from the host, outside the runner container."""
    import re
    if not isinstance(source_container_name, str) or not re.fullmatch(
            r"atlas-kubekit-pg-e2e-[0-9a-f]{12}-source", source_container_name):
        raise RuntimeError("source isolation accepts only this E2E run's source container")
    if not isinstance(runner_name, str) or not re.fullmatch(
            r"atlas-kubekit-pg-e2e-[0-9a-f]{12}-runner", runner_name):
        raise RuntimeError("source isolation accepts only this E2E run's runner container")
    request_directory = Path(request_directory)
    confirmation_file = Path(confirmation_file)
    process = popen_factory(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline, confirmed = monotonic_fn() + timeout, False
    try:
        while monotonic_fn() < deadline:
            request = request_directory / "requested"
            if request.exists():
                info = request.lstat()
                if (not request.is_file() or request.is_symlink() or info.st_mode & 0o077
                        or request.read_text(encoding="utf-8")
                        != "stop-this-e2e-source-before-restore\n"):
                    raise RuntimeError("E1 source-isolation request is invalid")
                run_fn(["docker", "stop", source_container_name], timeout=30)
                state = run_fn([
                    "docker", "inspect", "--format", "{{.State.Running}}", source_container_name
                ], timeout=20).stdout.strip()
                if state != "false":
                    raise RuntimeError("PostgreSQL E2E source container did not stop")
                probe = run_fn([
                    "docker", "exec", runner_name, "pg_isready", "--host", "atlas-pg-source",
                    "--port", "5432",
                ], timeout=10, check=False)
                if probe.returncode not in (1, 2):
                    raise RuntimeError("PostgreSQL E2E source did not become unreachable")
                confirmation_file.write_text(
                    "source-stopped-and-unreachable\n", encoding="utf-8"
                )
                confirmed = True
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                if process.returncode != 0:
                    detail = (stderr or stdout).strip()[-2000:]
                    raise RuntimeError(
                        f"isolated PostgreSQL smoke command failed ({process.returncode}): {detail}"
                    )
                if not confirmed:
                    raise RuntimeError("E1 runner completed without requesting source isolation")
                return SimpleNamespace(stdout=stdout, stderr=stderr,
                                       returncode=process.returncode)
            if confirmed and request.exists():
                request.unlink()
            sleep_fn(0.1)
        raise RuntimeError("timed out during E1 source-isolation restore")
    except Exception:
        if process.poll() is None:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
        raise


def _run_protection_runtime_cli(*, state_directory, cluster_identity, object_id,
                                source_password, target_password, s3_values, recipient,
                                identity_file, source_isolation_request=None,
                                source_isolation_confirmation=None):
    """Exercise shipped 06 P4/U1 backup and U5 isolated PostgreSQL restore flows."""
    from scripts.operations.protection.policy import PolicyStore
    from scripts.operations.protection.reference_store import ProtectedReferenceStore
    from scripts.operations.protection.run_history import RunHistory
    from scripts.operations.protection.s3_store import S3Config, S3Store
    from scripts.operations.protection.s3_recovery_points import discover_recovery_points
    from scripts.operations.protection.postgresql_restore_workflow import confirmation_text

    root = Path(state_directory) / "protection-runtime-cli"
    profile_dir = root / "profiles"
    policy_dir = root / "policies"
    history_dir = root / "history"
    artifact_dir = root / "artifacts"
    references = ProtectedReferenceStore(profile_dir)
    target_ref = "secret://s3/runtime-e2e@v1"
    source_credential_ref = "secret://postgresql/runtime-e2e@v1"
    source_config_ref = "source://postgresql/runtime-e2e@v1"
    recovery_key_ref = "age/runtime-e2e@v1"
    policy_id = "runtime-e2e-" + uuid.uuid4().hex[:12]
    target_id = s3_values["targetId"]
    references.save_s3_credential(
        target_ref, access_key=s3_values["accessKey"], secret_key=s3_values["secretKey"],
        session_token=s3_values.get("sessionToken", ""),
    )
    references.save_postgresql_credential(
        source_credential_ref, username="atlas", password=source_password,
    )
    restore_credential_ref = "secret://postgresql/runtime-restore-target@v1"
    references.save_postgresql_credential(
        restore_credential_ref, username="atlas", password=target_password,
    )
    references.save_postgresql_source(
        source_config_ref, host="atlas-pg-source", port=5432,
        credential_ref=source_credential_ref, tls_ca_path="/root/.postgresql/root.crt",
    )
    references.save_age_recipient(recovery_key_ref, recipient=recipient)
    references.save_target(
        target_id, endpoint=s3_values["endpoint"], bucket=s3_values["bucket"],
        region=s3_values.get("region", "us-east-1"), credential_ref=target_ref,
        allow_private_http=s3_values.get("insecureLabHttp") is True,
    )
    policy = {
        "schemaVersion": "backup-policy/v1beta2", "policyId": policy_id,
        "clusterIdentity": cluster_identity, "objectKind": "postgresql",
        "objectId": object_id, "namespace": None, "objectName": "atlas_source",
        "periodSeconds": 3600, "retentionCount": 2, "targetId": target_id,
        "credentialRef": target_ref, "sourceConfigRef": source_config_ref,
        "recoveryKeyRef": recovery_key_ref, "enabled": True,
    }
    PolicyStore(policy_dir).save(policy)

    command = [
        "bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
        "--protection-backup-run", "--policy-cluster-identity", cluster_identity,
        "--policy-id", policy_id, "--policy-dir", str(policy_dir),
        "--protection-history-dir", str(history_dir), "--profile-dir", str(profile_dir),
        "--protection-artifact-dir", str(artifact_dir),
    ]
    result = _run(command, timeout=120, check=False)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0 or "Backup state: published;" not in output:
        raise RuntimeError("formal 06 P4/U1 execution failed safely: " + output[-1000:])
    import re
    match = re.search(r"request ID: (req-[0-9a-f]{32}); recovery point: (rp-[0-9a-f]{32})", output)
    if not match:
        raise RuntimeError("formal 06 P4/U1 output did not expose its request and point IDs")
    request_id, recovery_point_id = match.groups()
    attempts = RunHistory(history_dir).attempts(cluster_identity, request_id)
    if len(attempts) != 1 or attempts[0]["status"] != "published" \
            or attempts[0]["recoveryPointId"] != recovery_point_id:
        raise RuntimeError("formal 06 P4/U1 history does not match its published result")
    config = S3Config.from_env({
        "ATLAS_S3_ENDPOINT": s3_values["endpoint"],
        "ATLAS_S3_BUCKET": s3_values["bucket"],
        "ATLAS_S3_REGION": s3_values.get("region", "us-east-1"),
        "ATLAS_S3_TARGET_ID": target_id,
        "ATLAS_S3_ACCESS_KEY": s3_values["accessKey"],
        "ATLAS_S3_SECRET_KEY": s3_values["secretKey"],
        "ATLAS_S3_INSECURE_LAB_HTTP": "1" if s3_values.get("insecureLabHttp") is True else "",
    })
    points = discover_recovery_points(S3Store(config), cluster_identity)
    if not any(point["recoveryPointId"] == recovery_point_id
               and point["policyId"] == policy_id for point in points):
        raise RuntimeError("formal 06 P4/U1 result is absent from the remote recovery-point catalog")
    for path in (history_dir / "backup-runs.sqlite", *policy_dir.glob("*.json")):
        payload = path.read_bytes()
        if any(secret.encode("utf-8") in payload for secret in (
                source_password, s3_values["accessKey"], s3_values["secretKey"])):
            raise RuntimeError("formal 06 P4/U1 leaked a credential into policy or run history")
    if any(secret in output for secret in (source_password, s3_values["accessKey"], s3_values["secretKey"])):
        raise RuntimeError("formal 06 P4/U1 leaked a credential into command output")

    restore_target_id = "pg-runtime-e2e-isolated"
    age_reference = "age/runtime-e2e@v1"
    profile_commands = (
        ["--profile-kind", "postgresql-restore-target", "--profile-target-id", restore_target_id,
         "--profile-host", "atlas-pg-target", "--profile-port", "5432",
         "--profile-credential-ref", restore_credential_ref,
         "--profile-tls-ca-path", "/root/.postgresql/root.crt", "--profile-isolated"],
        ["--profile-kind", "age-private-identity", "--profile-reference", age_reference,
         "--profile-identity-file", str(identity_file)],
    )
    for extra in profile_commands:
        registration = _run([
            "bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
            "--protection-profile-save", "--profile-dir", str(profile_dir), *extra,
        ], timeout=30, check=False)
        if registration.returncode:
            raise RuntimeError("06 U5 protected target registration failed safely: "
                               + registration.stderr[-1000:])

    rules = {
        "schemaVersion": "postgresql-restore-verification/v1",
        "restoreTargetId": restore_target_id,
        "knownRows": [{
            "schema": "public", "table": "inventory",
            "match": {"sku": "known-a"}, "expected": {"id": 1, "quantity": 3},
        }],
        "constraints": [
            {"schema": "public", "table": "inventory", "name": "inventory_pkey"},
            {"schema": "public", "table": "inventory", "name": "inventory_sku_key"},
            {"schema": "public", "table": "inventory", "name": "inventory_quantity_check"},
        ],
        "writeProbe": {
            "schema": "atlas_kubekit", "table": "restore_verification_probe",
            "keyColumn": "probe_id", "valueColumn": "probe_value", "valuePrefix": "u5-e2e",
        },
    }
    rules_file = root / "postgresql-restore-verification.json"
    _write_secret(rules_file, json.dumps(rules, separators=(",", ":")))
    rules_saved = _run([
        "bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
        "--protection-profile-save", "--profile-kind", "postgresql-restore-verification",
        "--profile-dir", str(profile_dir), "--profile-target-id", restore_target_id,
        "--profile-verification-file", str(rules_file),
    ], timeout=30, check=False)
    if rules_saved.returncode:
        raise RuntimeError("06 U5 verification-rule registration failed safely: "
                           + rules_saved.stderr[-1000:])

    if source_isolation_request is not None or source_isolation_confirmation is not None:
        if not source_isolation_request or not source_isolation_confirmation:
            raise RuntimeError("E1 source-isolation handshake configuration is incomplete")
        _request_source_isolation(source_isolation_request, source_isolation_confirmation)
        print("E1: source PostgreSQL stopped and unreachable before official 06 restore")

    restore_request = {
        "schemaVersion": "postgresql-restore-request/v1beta1",
        "clusterIdentity": cluster_identity,
        "recoveryPointId": recovery_point_id,
        "restoreRequestId": "restore-" + uuid.uuid4().hex,
        "restoreTargetId": restore_target_id,
        "targetDatabase": "inventory_u5_restored",
    }
    request_file = root / "postgresql-restore-request.json"
    _write_secret(request_file, json.dumps(restore_request, separators=(",", ":")))
    restore_confirmation = confirmation_text(restore_request)
    restore = _run([
        "bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
        "--protection-postgresql-restore",
        "--profile-dir", str(profile_dir),
        "--protection-artifact-dir", str(artifact_dir),
        "--protection-history-dir", str(history_dir),
        "--postgresql-restore-request-file", str(request_file),
        "--postgresql-restore-s3-target-id", target_id,
        "--postgresql-restore-confirmation", restore_confirmation,
    ], timeout=180, check=False)
    restore_output = restore.stdout + restore.stderr
    if restore.returncode or '"status": "succeeded"' not in restore_output:
        raise RuntimeError("formal 06 U5 PostgreSQL restore failed safely: "
                           + restore_output[-1800:])
    if any(secret in restore_output for secret in (
            source_password, target_password, s3_values["accessKey"], s3_values["secretKey"])):
        raise RuntimeError("formal 06 U5 output contains a credential")
    verify_request = [
        "psql", "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
        "--host", "atlas-pg-target", "--port", "5432", "--username", "atlas",
        "--dbname", "inventory_u5_restored", "--command",
        "SELECT count(*) || ':' || sum(quantity) FROM inventory",
    ]
    _write_secret(root / "verify-target.pgpass",
                  "atlas-pg-target:5432:*:atlas:" + target_password + "\n")
    restored = _run(verify_request, timeout=30, env={**os.environ,
        "PGPASSFILE": str(root / "verify-target.pgpass"), "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": "/root/.postgresql/root.crt"}, check=False)
    if restored.returncode or restored.stdout.strip() != "2:7":
        raise RuntimeError("06 U5 restored PostgreSQL database does not contain expected rows")
    print("U5: official 06 target registration, rule registration, exact preview confirmation, "
          "isolated restore and K1-V known-row/constraint/committed-write verification passed")
    return request_id, recovery_point_id


def _ensure_s3_bucket(store, request_error):
    """Create the dedicated E2E bucket, accepting only an explicit already-exists response."""
    try:
        store.create_bucket()
    except request_error as error:
        if error.status == 409 and error.code == "precondition-failed":
            return False
        raise RuntimeError(
            f"temporary RustFS E2E bucket creation failed ({error.status}, {error.code})"
        ) from None
    return True


def _validate_s3_server_clock(response_date, *, now=None, max_skew_seconds=900):
    """Fail before SigV4 writes when the object store clock is outside tolerance."""
    if not response_date:
        raise RuntimeError("S3 E2E health response has no HTTP Date header; clock skew cannot be checked")
    try:
        server_time = parsedate_to_datetime(response_date)
    except (TypeError, ValueError, OverflowError):
        raise RuntimeError("S3 E2E health response has an invalid HTTP Date header") from None
    if server_time.tzinfo is None:
        raise RuntimeError("S3 E2E health response Date header has no timezone")
    local_time = now or datetime.now(timezone.utc)
    if local_time.tzinfo is None:
        raise ValueError("local clock reference must include a timezone")
    skew = abs((server_time.astimezone(timezone.utc) - local_time.astimezone(timezone.utc)).total_seconds())
    if skew > max_skew_seconds:
        raise RuntimeError(
            f"S3 E2E server clock skew is {int(skew)} seconds; "
            f"maximum allowed is {max_skew_seconds} seconds"
        )


def _prepare_s3_bucket(store, request_error, endpoint, *, opener=None, sleep_fn=None,
                       max_attempts=60, now=None):
    """Require healthy, synchronized S3 before the E2E bucket write side effect."""
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    if opener is None:
        from urllib.request import urlopen
        opener = urlopen
    sleeper = sleep_fn or time.sleep
    for attempt in range(max_attempts):
        try:
            response = opener(endpoint + "/health/ready", timeout=2)
        except Exception:
            if attempt + 1 == max_attempts:
                raise RuntimeError("temporary RustFS E2E service did not become ready") from None
            sleeper(1)
            continue
        with response:
            if response.status != 200:
                raise RuntimeError("temporary RustFS E2E service readiness check failed")
            _validate_s3_server_clock(response.headers.get("Date"), now=now)
        return _ensure_s3_bucket(store, request_error)
    raise RuntimeError("temporary RustFS E2E service did not become ready")


def _certificate_bundle(directory):
    ca_key = directory / "ca.key"
    ca_cert = directory / "ca.crt"
    server_key = directory / "server.key"
    server_csr = directory / "server.csr"
    server_cert = directory / "server.crt"
    extensions = directory / "server.ext"
    extensions.write_text(
        "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:atlas-pg-source,DNS:atlas-pg-target\n",
        encoding="utf-8",
    )
    _run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
          "-subj", "/CN=Atlas PostgreSQL E2E CA", "-keyout", str(ca_key),
          "-out", str(ca_cert)])
    _run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj",
          "/CN=atlas-pg-source", "-keyout", str(server_key), "-out", str(server_csr)])
    _run(["openssl", "x509", "-req", "-in", str(server_csr), "-CA", str(ca_cert),
          "-CAkey", str(ca_key), "-CAcreateserial", "-days", "2", "-extfile",
          str(extensions), "-out", str(server_cert)])
    os.chmod(server_key, 0o600)
    return ca_cert


def _wait_database(name):
    for _ in range(60):
        result = _run(["docker", "exec", name, "pg_isready", "-U", "atlas", "-d", "postgres"],
                      timeout=5, check=False)
        if result.returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError(f"isolated PostgreSQL service {name} did not become ready")


def _start_database(name, alias, network, password_file, cert_directory, database=None):
    command = [
        "docker", "run", "--detach", "--name", name,
        "--label", "atlas-kubekit.owner=postgresql-backup-restore-smoke",
        "--label", "atlas-kubekit.run=" + network,
        "--network", network, "--network-alias", alias,
        "--env", "POSTGRES_USER=atlas", "--env", "POSTGRES_PASSWORD_FILE=/run/secrets/pg_password",
        "--mount", f"type=bind,src={password_file},dst=/run/secrets/pg_password,readonly",
        "--mount", f"type=bind,src={cert_directory},dst=/atlas-certs,readonly",
        "--env", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
    ]
    if database:
        command.extend(("--env", "POSTGRES_DB=" + database))
    command.extend(("postgres:16", "bash", "-c",
                    "install -o postgres -g postgres -m 0644 /atlas-certs/server.crt /tmp/atlas-server.crt "
                    "&& install -o postgres -g postgres -m 0600 /atlas-certs/server.key /tmp/atlas-server.key "
                    "&& exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/atlas-server.crt "
                    "-c ssl_key_file=/tmp/atlas-server.key"))
    _run(command)
    _wait_database(name)


def _inside(args):
    from scripts.operations.models import OperationError
    from scripts.operations.protection.postgresql_backup import (
        AgeRecipientResolver, PostgreSQLBackupEngine, PostgreSQLCredentialResolver,
        PostgreSQLLogin, PostgreSQLSource, parameters_sha256,
    )
    from scripts.operations.protection.postgresql_restore import (
        AgeIdentityResolver, PostgreSQLRestoreEngine,
    )
    from scripts.operations.protection.restore_execution import PostgreSQLRestoreExecution
    from scripts.operations.protection.postgresql_restore_target import PostgreSQLRestoreTarget
    from scripts.operations.protection.postgresql_restore_verification import PostgreSQLRestoreTargetVerifier
    from scripts.operations.protection.restore_history import SQLiteRestoreOutcomeStore
    from scripts.operations.protection.backup_execution import (
        BackupExecution, RunHistory, S3RecoveryPointAdapter,
    )
    from scripts.operations.protection.s3_recovery_points import (
        discover_recovery_points, select_recovery_point,
    )
    from scripts.operations.protection.s3_store import S3Config, S3Store
    from scripts.operations.protection.s3_store import S3RequestError

    state_directory = Path(args.state_directory)
    state_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_directory, 0o700)
    source_password = Path(args.source_password_file).read_text(encoding="utf-8")
    target_password = Path(args.target_password_file).read_text(encoding="utf-8")
    identity = state_directory / "age-identity.txt"
    _run(["age-keygen", "-o", str(identity)])
    os.chmod(identity, 0o600)
    recipient = _run(["age-keygen", "-y", str(identity)]).stdout.strip()

    class Credentials(PostgreSQLCredentialResolver):
        def resolve(self, reference):
            if reference == "secret://atlas-e2e/source@v1":
                return PostgreSQLLogin("atlas", source_password)
            if reference == "secret://atlas-e2e/target@v1":
                return PostgreSQLLogin("atlas", target_password)
            raise KeyError("unknown test reference")

    class Recipients(AgeRecipientResolver):
        def resolve(self, reference):
            if reference != "atlas-e2e-key-v1":
                raise KeyError("unknown test key")
            return recipient

    class Identities(AgeIdentityResolver):
        def resolve(self, reference):
            if reference != "atlas-e2e-key-v1":
                raise KeyError("unknown test key")
            return identity

    credentials = Credentials()
    source = PostgreSQLSource(
        "atlas-pg-source", 5432, "secret://atlas-e2e/source@v1", "atlas-e2e-key-v1"
    )
    source_engine = PostgreSQLBackupEngine(
        source, state_directory / "artifacts", credentials, Recipients()
    )
    try:
        engine_version = source_engine.engine_version("atlas_source")
    except OperationError as error:
        diagnostics = {}
        for command in (("pg_dump", "--version"), ("age", "--version")):
            result = _run(list(command), timeout=10, check=False)
            diagnostics[command[0]] = {"exitCode": result.returncode,
                                       "version": result.stdout.strip()[:120]}
        diagnostic_passfile = state_directory / "diagnostic.pgpass"
        _write_secret(diagnostic_passfile,
                      f"{source.host}:{source.port}:atlas_source:atlas:{source_password}\n")
        env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
        env.update(PGPASSFILE=str(diagnostic_passfile), PGSSLMODE="verify-full")
        result = subprocess.run(
            ["psql", "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
             "--host", source.host, "--port", str(source.port), "--username", "atlas",
             "--dbname", "atlas_source", "--command", "SHOW server_version"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, timeout=10, check=False,
        )
        diagnostics["serverVersionQuery"] = {"exitCode": result.returncode,
                                              "version": result.stdout.decode(errors="replace").strip()[:120]}
        diagnostic_passfile.unlink()
        raise RuntimeError("D1 real PostgreSQL preflight failed (" + error.key + "); safe diagnostics="
                           + json.dumps(diagnostics, sort_keys=True)) from None
    run_scope = uuid.uuid4().hex
    cluster_identity = "atlas-postgresql-e2e-" + run_scope
    peer_cluster_identity = cluster_identity + "-peer"
    policy_id = "atlas-postgresql-e2e-" + run_scope
    request_id = "request-" + run_scope
    s3_store = None
    s3_scoped_prefixes = (
        "requests/" + cluster_identity + "/", cluster_identity + "/",
        "requests/" + peer_cluster_identity + "/", peer_cluster_identity + "/",
    )
    s3_cleanup = None
    if args.s3_config_file:
        config_path = Path(args.s3_config_file)
        if config_path.is_symlink() or config_path.stat().st_mode & 0o077:
            raise RuntimeError("S3 E2E configuration file is not private")
        s3_values = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(s3_values, dict):
            raise RuntimeError("S3 E2E configuration is invalid")
        s3_env = {
            "ATLAS_S3_ENDPOINT": s3_values.get("endpoint", ""),
            "ATLAS_S3_BUCKET": s3_values.get("bucket", ""),
            "ATLAS_S3_TARGET_ID": s3_values.get("targetId", ""),
            "ATLAS_S3_ACCESS_KEY": s3_values.get("accessKey", ""),
            "ATLAS_S3_SECRET_KEY": s3_values.get("secretKey", ""),
            "ATLAS_S3_REGION": s3_values.get("region", "us-east-1"),
        }
        if s3_values.get("sessionToken"):
            s3_env["ATLAS_S3_SESSION_TOKEN"] = s3_values["sessionToken"]
        if s3_values.get("insecureLabHttp") is True:
            s3_env["ATLAS_S3_INSECURE_LAB_HTTP"] = "1"
        s3_config = S3Config.from_env(s3_env)
        s3_store = S3Store(s3_config)
        if s3_values.get("createBucket") is True:
            _prepare_s3_bucket(s3_store, S3RequestError, s3_config.endpoint)
        if any(s3_store.list(prefix)[0] for prefix in s3_scoped_prefixes):
            raise RuntimeError("unique S3 E2E namespace is unexpectedly occupied")
        def clean_e2e_objects():
            # This run owns only fresh, UUID-scoped prefixes in the existing lab bucket.
            for prefix in s3_scoped_prefixes:
                token, seen = None, set()
                while True:
                    page, next_token = s3_store.list(prefix, token)
                    for row in page:
                        s3_store.delete(row.key)
                    if next_token is None:
                        break
                    if next_token in seen:
                        break
                    seen.add(next_token)
                    token = next_token
        s3_cleanup = clean_e2e_objects
        import atexit
        atexit.register(s3_cleanup)
    database_source = PostgreSQLSource(
        source.host, source.port, source.credential_ref, source.recovery_key_ref
    )
    params = parameters_sha256("atlas_source", database_source)
    request = {
        "clusterIdentity": cluster_identity,
        "policyId": policy_id,
        "requestId": request_id,
        "objectKind": "postgresql",
        "objectId": "atlas-postgresql-e2e-db",
        "namespace": None,
        "objectName": "atlas_source",
        "targetId": s3_store.target_id if s3_store else "atlas-postgresql-e2e-target",
        "parametersSha256": params,
        "engineVersion": engine_version,
        "formatVersion": "pg-custom-age-v1",
    }
    if s3_store:
        backup_history = RunHistory(state_directory / "backup-history")
        class CountingBackupEngine:
            def __init__(self, delegate):
                self.delegate = delegate
                self.executions = 0

            def execute(self, backup_request, run_id):
                self.executions += 1
                return self.delegate.execute(backup_request, run_id)

        class DropFirstPublicationReceipt:
            def __init__(self, delegate):
                self.delegate = delegate
                self.dropped = False

            def find(self, source_cluster_identity, source_request_id):
                return self.delegate.find(source_cluster_identity, source_request_id)

            def publish(self, point, attempt, encrypted_artifact):
                result = self.delegate.publish(point, attempt, encrypted_artifact)
                if not self.dropped:
                    self.dropped = True
                    raise OperationError("ops.protection.publication_unknown")
                return result

        counting_engine = CountingBackupEngine(source_engine)
        lost_receipt_publisher = DropFirstPublicationReceipt(S3RecoveryPointAdapter(s3_store))
        coordinator = BackupExecution(backup_history, counting_engine, lost_receipt_publisher)
        first_attempt = coordinator.execute(request)
        if first_attempt["state"] != "publication-unknown" or first_attempt["recoveryPoint"] is not None:
            raise RuntimeError("P2 did not record the simulated lost publication receipt as unknown")
        coordinated = coordinator.execute(request)
        if coordinated["state"] != "published" or coordinated["recoveryPoint"] is None:
            raise RuntimeError("D1/P2/S3 publication failed safely; state=" + coordinated["state"])
        manifest = coordinated["recoveryPoint"]
        attempts = backup_history.attempts(cluster_identity, request_id)
        if (len(attempts) != 2
                or [item["status"] for item in attempts] != ["publication-unknown", "published"]
                or attempts[0]["recoveryPointId"] is not None
                or attempts[1]["recoveryPointId"] != manifest["recoveryPointId"]
                or counting_engine.executions != 1
                or not coordinated["replayed"]):
            raise RuntimeError("P2 local history and S3 recovery point do not agree")
        discovered = discover_recovery_points(s3_store, cluster_identity)
        selected = select_recovery_point(
            discovered, "postgresql", "atlas_source", object_id=request["objectId"]
        )
        if selected != manifest:
            raise RuntimeError("S3 discovery did not return the P2-published PostgreSQL point")
        artifact = state_directory / manifest["artifact"]["fileName"]
        source_artifact = (state_directory / "artifacts" / manifest["runId"]
                           / manifest["artifact"]["fileName"])
        peer_manifest = json.loads(json.dumps(manifest))
        peer_manifest.update(
            clusterIdentity=peer_cluster_identity,
            policyId=policy_id + "-peer",
            requestId="request-peer-" + run_scope,
            runId="run-peer-" + run_scope,
            recoveryPointId="rp-peer-" + run_scope,
        )
        peer_attempt = {
            "schemaVersion": "backup-run/v1beta1",
            "clusterIdentity": peer_cluster_identity,
            "policyId": peer_manifest["policyId"],
            "requestId": peer_manifest["requestId"],
            "runId": peer_manifest["runId"],
            "objectKind": peer_manifest["objectKind"],
            "objectId": peer_manifest["objectId"],
            "namespace": peer_manifest["namespace"],
            "objectName": peer_manifest["objectName"],
            "startedAt": peer_manifest["dataAt"],
            "endedAt": None,
            "status": "running",
            "errorCode": None,
            "recoveryPointId": None,
        }
        peer_status, _ = S3RecoveryPointAdapter(s3_store).publish(
            peer_manifest, peer_attempt, source_artifact
        )
        if peer_status != "published":
            raise RuntimeError("U2 same-name peer recovery point was not isolated and published")
        # Exercise the supported operator entrypoints as well as the adapter. This catches
        # drift in CLI argument wiring, environment loading, JSON output, and verified fetch.
        from scripts.operations.cli import main as operations_main

        report_directory = state_directory / "06-recovery-reports"
        report_directory.mkdir(mode=0o700)
        env_snapshot = {key: os.environ.get(key) for key in s3_env}
        os.environ.update(s3_env)
        try:
            list_stdout, list_stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(list_stdout), contextlib.redirect_stderr(list_stderr):
                list_status = operations_main([
                    "--lang", "en", "--recovery-points-list",
                    "--recovery-cluster-identity", cluster_identity,
                    "--recovery-object-kind", "postgresql",
                    "--recovery-object-id", request["objectId"],
                    "--output-dir", str(report_directory),
                ])
            if list_status != 0:
                raise RuntimeError("06 recovery-point list CLI failed safely")
            preview = json.loads(list_stdout.getvalue())
            rows = preview.get("recoveryPoints", [])
            if (preview.get("schemaVersion") != "recovery-point-preview/v1beta1"
                    or preview.get("count") != 1 or len(rows) != 1
                    or rows[0].get("recoveryPointId") != manifest["recoveryPointId"]
                    or rows[0].get("clusterIdentity") != cluster_identity
                    or rows[0].get("objectId") != peer_manifest["objectId"]
                    or rows[0].get("objectName") != peer_manifest["objectName"]
                    or rows[0].get("availability") != "present-size-matches-unverified"):
                raise RuntimeError("06 recovery-point list CLI returned unexpected preview")

            peer_stdout, peer_stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(peer_stdout), contextlib.redirect_stderr(peer_stderr):
                peer_status = operations_main([
                    "--lang", "en", "--recovery-points-list",
                    "--recovery-cluster-identity", peer_cluster_identity,
                    "--recovery-object-kind", "postgresql",
                    "--recovery-object-id", request["objectId"],
                    "--output-dir", str(report_directory),
                ])
            peer_preview = json.loads(peer_stdout.getvalue())
            peer_rows = peer_preview.get("recoveryPoints", [])
            if (peer_status != 0 or peer_preview.get("count") != 1 or len(peer_rows) != 1
                    or peer_rows[0].get("clusterIdentity") != peer_cluster_identity
                    or peer_rows[0].get("recoveryPointId") != peer_manifest["recoveryPointId"]
                    or peer_rows[0].get("objectId") != rows[0].get("objectId")
                    or peer_rows[0].get("objectName") != rows[0].get("objectName")):
                raise RuntimeError("06 recovery-point CLI did not isolate same-name clusters")

            fetch_stdout, fetch_stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(fetch_stdout), contextlib.redirect_stderr(fetch_stderr):
                fetch_status = operations_main([
                    "--lang", "en", "--recovery-point-fetch",
                    "--recovery-cluster-identity", cluster_identity,
                    "--recovery-point-id", manifest["recoveryPointId"],
                    "--recovery-destination", str(artifact),
                    "--output-dir", str(report_directory),
                ])
            if fetch_status != 0:
                raise RuntimeError("06 recovery-point fetch CLI failed safely")
            fetch_result = json.loads(fetch_stdout.getvalue())
            if (fetch_result.get("schemaVersion") != "recovery-point-fetch/v1beta1"
                    or fetch_result.get("recoveryPointId") != manifest["recoveryPointId"]
                    or fetch_result.get("sha256") != manifest["artifact"]["sha256"]
                    or fetch_result.get("integrity") != "sha256-and-size-verified"
                    or Path(fetch_result.get("verifiedPath", "")) != artifact):
                raise RuntimeError("06 recovery-point fetch CLI returned unexpected verification")
            wrong_scope_stdout, wrong_scope_stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(wrong_scope_stdout), contextlib.redirect_stderr(wrong_scope_stderr):
                wrong_scope_status = operations_main([
                    "--lang", "en", "--recovery-point-fetch",
                    "--recovery-cluster-identity", peer_cluster_identity,
                    "--recovery-point-id", manifest["recoveryPointId"],
                    "--recovery-destination", str(state_directory / "wrong-scope.age"),
                    "--output-dir", str(report_directory),
                ])
            if wrong_scope_status == 0 or (state_directory / "wrong-scope.age").exists():
                raise RuntimeError("06 recovery-point fetch accepted a cross-cluster point")
            previous_access_key = os.environ.get("ATLAS_S3_ACCESS_KEY")
            os.environ["ATLAS_S3_ACCESS_KEY"] = "invalid-e2e-" + uuid.uuid4().hex
            credential_stdout, credential_stderr = io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(credential_stdout), contextlib.redirect_stderr(credential_stderr):
                    credential_status = operations_main([
                        "--lang", "en", "--recovery-points-list",
                        "--recovery-cluster-identity", cluster_identity,
                        "--output-dir", str(report_directory),
                    ])
            finally:
                if previous_access_key is None:
                    os.environ.pop("ATLAS_S3_ACCESS_KEY", None)
                else:
                    os.environ["ATLAS_S3_ACCESS_KEY"] = previous_access_key
            if (credential_status == 0
                    or "configured credentials" not in credential_stderr.getvalue()):
                raise RuntimeError("06 recovery-point CLI did not classify rejected S3 credentials")

            peer_artifact_key = "/".join((
                peer_cluster_identity, peer_manifest["policyId"],
                peer_manifest["recoveryPointId"], peer_manifest["runId"],
                peer_manifest["artifact"]["fileName"],
            ))
            s3_store.put_bytes(peer_artifact_key, b"x" * peer_manifest["artifact"]["size"])
            corrupt_destination = state_directory / "corrupt-peer.age"
            corrupt_stdout, corrupt_stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(corrupt_stdout), contextlib.redirect_stderr(corrupt_stderr):
                corrupt_status = operations_main([
                    "--lang", "en", "--recovery-point-fetch",
                    "--recovery-cluster-identity", peer_cluster_identity,
                    "--recovery-point-id", peer_manifest["recoveryPointId"],
                    "--recovery-destination", str(corrupt_destination),
                    "--output-dir", str(report_directory),
                ])
            if (corrupt_status == 0 or corrupt_destination.exists()
                    or "SHA-256" not in corrupt_stderr.getvalue()):
                raise RuntimeError("06 recovery-point CLI did not reject a corrupt artifact safely")
            captured = (list_stdout.getvalue() + list_stderr.getvalue()
                        + peer_stdout.getvalue() + peer_stderr.getvalue()
                        + fetch_stdout.getvalue() + fetch_stderr.getvalue()
                        + wrong_scope_stdout.getvalue() + wrong_scope_stderr.getvalue()
                        + credential_stdout.getvalue() + credential_stderr.getvalue()
                        + corrupt_stdout.getvalue() + corrupt_stderr.getvalue()).encode()
            if any(s3_env[name].encode() in captured for name in (
                    "ATLAS_S3_ACCESS_KEY", "ATLAS_S3_SECRET_KEY") if s3_env.get(name)):
                raise RuntimeError("06 recovery-point CLI output contains an S3 credential")
        finally:
            for key, value in env_snapshot.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        if not artifact.is_file() or artifact.stat().st_size != manifest["artifact"]["size"]:
            raise RuntimeError("S3 retrieval did not produce the published encrypted artifact")
        digest_builder = hashlib.sha256()
        with artifact.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest_builder.update(chunk)
        digest = digest_builder.hexdigest()
        if digest != manifest["artifact"]["sha256"]:
            raise RuntimeError("06 recovery-point fetch CLI artifact SHA-256 differs from manifest")
        history_bytes = backup_history.path.read_bytes()
        if any(s3_env[name].encode() in history_bytes for name in (
                "ATLAS_S3_ACCESS_KEY", "ATLAS_S3_SECRET_KEY") if s3_env.get(name)):
            raise RuntimeError("P2 history contains a credential sentinel")
        print("B3/U2: real D1/P2 -> RustFS; 06 CLI isolated same-name clusters, verified fetch, rejected cross-cluster fetch, invalid credentials and corrupt artifacts")
        print("B3/S1: lost publication receipt reconciled by retry; two P2 attempts resolve to one remote point without repeating D1 export")
    else:
        try:
            manifest, artifact = source_engine.execute(request, "run-" + uuid.uuid4().hex)
        except OperationError as error:
            raise RuntimeError("D1 real PostgreSQL export/encryption failed: " + error.key) from None

    target_engine = PostgreSQLRestoreEngine(
        "atlas-pg-target", 5432, "secret://atlas-e2e/target@v1", credentials,
        Identities(), state_directory / "restore",
    )
    pgpass = state_directory / "verify.pgpass"
    _write_secret(pgpass, f"atlas-pg-target:5432:*:atlas:{target_password}\n")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(PGPASSFILE=str(pgpass), PGSSLMODE="verify-full")
    query = ["psql", "--no-psqlrc", "--no-password", "--tuples-only", "--no-align",
             "--quiet", "--host", "atlas-pg-target", "--port", "5432", "--username", "atlas",
             "--dbname", "atlas_restored", "--command"]

    verification_rules = {
        "schemaVersion": "postgresql-restore-verification/v1",
        "restoreTargetId": "atlas-postgresql-e2e-isolated-target",
        "knownRows": [{
            "schema": "public", "table": "inventory",
            "match": {"sku": "known-a"},
            "expected": {"id": 1, "quantity": 3},
        }],
        "constraints": [
            {"schema": "public", "table": "inventory", "name": "inventory_pkey"},
            {"schema": "public", "table": "inventory", "name": "inventory_sku_key"},
            {"schema": "public", "table": "inventory", "name": "inventory_quantity_check"},
        ],
        "writeProbe": {
            "schema": "atlas_kubekit", "table": "restore_verification_probe",
            "keyColumn": "probe_id", "valueColumn": "probe_value",
            "valuePrefix": "d2-e2e",
        },
    }
    verifier_target = PostgreSQLRestoreTarget(
        "atlas-postgresql-e2e-isolated-target", "atlas-pg-target", 5432,
        "secret://atlas-e2e/target@v1", None, True,
    )
    target_verifier = PostgreSQLRestoreTargetVerifier(
        verifier_target, credentials, verification_rules,
    )

    outcome_store = SQLiteRestoreOutcomeStore(state_directory / "restore-history")
    restore_execution = PostgreSQLRestoreExecution(
        target_engine, target_verifier, outcome_store,
    )
    try:
        outcome = restore_execution.execute(
            manifest, artifact, restore_request_id="e2e-restore-" + uuid.uuid4().hex,
            target_id="atlas-postgresql-e2e-isolated-target", target_database="atlas_restored",
        )
    except OperationError as error:
        raise RuntimeError("D2 real PostgreSQL result persistence failed: " + error.key) from None
    if outcome["status"] != "succeeded":
        raise RuntimeError("D2 real PostgreSQL restore was not verified; outcome="
                           + json.dumps(outcome, sort_keys=True))
    restored_server_version = _run(
        ["psql", "--no-psqlrc", "--no-password", "--tuples-only", "--no-align", "--quiet",
         "--host", "atlas-pg-target", "--port", "5432", "--username", "atlas",
         "--dbname", "atlas_restored", "--command", "SHOW server_version"],
        timeout=30, env=env,
    ).stdout.strip()

    admin_query = ["psql", "--no-psqlrc", "--no-password", "--tuples-only", "--no-align",
                   "--quiet", "--host", "atlas-pg-target", "--port", "5432", "--username", "atlas",
                   "--dbname", "postgres", "--command"]
    wrong_identity = state_directory / "wrong-age-identity.txt"
    _run(["age-keygen", "-o", str(wrong_identity)])
    os.chmod(wrong_identity, 0o600)

    class WrongIdentities(AgeIdentityResolver):
        def resolve(self, reference):
            if reference != "atlas-e2e-key-v1":
                raise KeyError("unknown test key")
            return wrong_identity

    wrong_key_engine = PostgreSQLRestoreEngine(
        "atlas-pg-target", 5432, "secret://atlas-e2e/target@v1", credentials,
        WrongIdentities(), state_directory / "wrong-key-restore",
    )
    wrong_key = PostgreSQLRestoreExecution(
        wrong_key_engine, target_verifier, outcome_store,
    ).execute(manifest, artifact, restore_request_id="e2e-wrong-key-" + uuid.uuid4().hex,
              target_id="atlas-postgresql-e2e-isolated-target", target_database="atlas_wrong_key")
    if (wrong_key["status"], wrong_key["errorCode"]) != ("failed", "credential-rejected"):
        raise RuntimeError("D2 wrong recovery key did not persist a safe failure outcome")
    absent = _run(admin_query + ["SELECT count(*) FROM pg_database WHERE datname='atlas_wrong_key'"],
                  timeout=30, env=env)
    if absent.stdout.strip() != "0":
        raise RuntimeError("D2 created a target database before rejecting the recovery key")

    conflict = PostgreSQLRestoreExecution(
        target_engine, target_verifier, outcome_store,
    ).execute(manifest, artifact, restore_request_id="e2e-target-conflict-" + uuid.uuid4().hex,
              target_id="atlas-postgresql-e2e-isolated-target", target_database="atlas_restored")
    if (conflict["status"], conflict["errorCode"]) != ("failed", "target-conflict"):
        raise RuntimeError("D2 existing-target conflict did not persist a safe failure outcome")
    persisted = outcome_store.list_for_object(
        manifest["clusterIdentity"], manifest["objectKind"], manifest["objectId"]
    )
    if len(persisted) != 3 or sorted(row["status"] for row in persisted) != [
        "failed", "failed", "succeeded"
    ]:
        raise RuntimeError("K1-V did not retain the success and both non-success restore outcomes")
    preserved = _run(query + ["SELECT count(*) FROM atlas_kubekit.restore_verification_probe"],
                     timeout=30, env=env)
    if preserved.stdout.strip() != "1":
        raise RuntimeError("D2 changed the registered persistent verification evidence unexpectedly")
    runtime_cli_result = None
    if args.protection_runtime_cli:
        if s3_store is None:
            raise RuntimeError("formal 06 P4/U1 execution requires an S3 E2E target")
        runtime_cli_result = _run_protection_runtime_cli(
            state_directory=state_directory, cluster_identity=cluster_identity,
            object_id=request["objectId"], source_password=source_password,
            target_password=target_password, s3_values=s3_values, recipient=recipient,
            identity_file=identity,
            source_isolation_request=("/run/e1-request"
                                      if args.stop_source_before_restore else None),
            source_isolation_confirmation=("/run/e1-confirmed"
                                           if args.stop_source_before_restore else None),
        )
    pgpass.unlink()
    if s3_cleanup:
        s3_cleanup()
        atexit.unregister(s3_cleanup)
        if any(s3_store.list(prefix)[0] for prefix in s3_scoped_prefixes):
            raise RuntimeError("B3 temporary S3 namespace was not fully cleaned")
    print("D1: real PostgreSQL 16 TLS verify-full export + age encryption passed")
    print("D2: new-database restore, known rows, 3 constraints and persistent write passed")
    print("D2: wrong-key rejection before create and existing-target preservation passed")
    print("K1-V: D2 success, wrong-key failure and target-conflict outcomes persisted")
    print("Recovery point: " + manifest["recoveryPointId"] + " (artifact SHA-256 verified)")
    print("Artifact SHA-256: " + manifest["artifact"]["sha256"])
    print("Source engine versions: " + manifest["engineVersion"] + " (" + manifest["formatVersion"] + ")")
    print("Target server: PostgreSQL " + restored_server_version)
    if runtime_cli_result:
        print("06 P4/U1: persisted v1beta2 policy executed and verified in run history + remote catalog")
        print("06 P4/U1 request/recovery point: " + " / ".join(runtime_cli_result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", choices=("atlas-postgresql-e2e",))
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--source-password-file")
    parser.add_argument("--target-password-file")
    parser.add_argument("--state-directory")
    parser.add_argument("--s3-config-file")
    parser.add_argument("--source-isolation-request")
    parser.add_argument("--source-isolation-confirmation")
    parser.add_argument("--local-rustfs", action="store_true",
                        help="start a disposable RustFS container for the integrated local E2E")
    parser.add_argument("--protection-runtime-cli", action="store_true",
                        help="also execute a persisted v1beta2 policy through the official 06 P4/U1 CLI")
    parser.add_argument("--stop-source-before-restore", action="store_true",
                        help="stop this run's isolated PostgreSQL source before official 06 U5 restore")
    args = parser.parse_args()
    if args.inside:
        if not all((args.source_password_file, args.target_password_file, args.state_directory)):
            parser.error("runner-only paths are required")
        if args.stop_source_before_restore and not all((
                args.source_isolation_request, args.source_isolation_confirmation)):
            parser.error("runner source isolation requires private handshake paths")
        if args.stop_source_before_restore and (
                args.source_isolation_request != "/run/e1-request"
                or args.source_isolation_confirmation != "/run/e1-confirmed"):
            parser.error("runner source-isolation paths must match the private registered mounts")
        _inside(args)
        return 0
    if args.confirm != "atlas-postgresql-e2e":
        parser.error("pass --confirm atlas-postgresql-e2e to create isolated PostgreSQL resources")
    if args.local_rustfs and args.s3_config_file:
        parser.error("--local-rustfs and --s3-config-file are mutually exclusive")
    if args.protection_runtime_cli and not (args.local_rustfs or args.s3_config_file):
        parser.error("--protection-runtime-cli requires an S3 E2E target")
    if args.stop_source_before_restore and not args.protection_runtime_cli:
        parser.error("--stop-source-before-restore requires --protection-runtime-cli")
    for executable in ("docker", "openssl"):
        if not shutil.which(executable):
            parser.error(f"{executable} is required")
    _run(["docker", "info"], timeout=20)
    run_id = uuid.uuid4().hex[:12]
    network = "atlas-kubekit-pg-e2e-" + run_id
    source_name = network + "-source"
    target_name = network + "-target"
    runner_name = network + "-runner"
    rustfs_name = network + "-rustfs"
    rustfs_volume = network + "-rustfs-data"
    runner_image = "atlas-kubekit-postgresql-e2e:" + run_id
    with tempfile.TemporaryDirectory(prefix="atlas-kubekit-pg-e2e-") as temporary:
        directory = Path(temporary)
        os.chmod(directory, 0o700)
        cert_directory = directory / "certs"
        cert_directory.mkdir(mode=0o700)
        ca_cert = _certificate_bundle(cert_directory)
        source_password_file = directory / "source-password"
        target_password_file = directory / "target-password"
        _write_secret(source_password_file, secrets.token_urlsafe(32))
        _write_secret(target_password_file, secrets.token_urlsafe(32))
        created_image = False
        network_created = False
        rustfs_created = False
        rustfs_volume_created = False
        s3_config_path = None
        try:
            _run(["docker", "network", "create", "--label",
                  "atlas-kubekit.owner=postgresql-backup-restore-smoke", network])
            network_created = True
            if args.local_rustfs:
                if _run(["docker", "image", "inspect", "rustfs/rustfs:1.0.0"],
                        timeout=20, check=False).returncode:
                    raise RuntimeError("cached rustfs/rustfs:1.0.0 image is required for --local-rustfs")
                access_key = secrets.token_hex(16).upper()
                secret_key = secrets.token_hex(32)
                s3_config_path = directory / "s3-config.json"
                env_path = directory / "rustfs.env"
                _write_secret(s3_config_path, json.dumps({
                    "endpoint": "http://atlas-e2e-rustfs:9000",
                    "bucket": "atlas-postgresql-e2e", "targetId": "local-rustfs-e2e",
                    "accessKey": access_key, "secretKey": secret_key,
                    "insecureLabHttp": True, "createBucket": True,
                }, separators=(",", ":")))
                _write_secret(env_path,
                              "RUSTFS_ACCESS_KEY=" + access_key + "\n"
                              "RUSTFS_SECRET_KEY=" + secret_key + "\n"
                              "RUSTFS_VOLUMES=/data\nRUSTFS_ADDRESS=0.0.0.0:9000\n"
                              "RUSTFS_CONSOLE_ADDRESS=127.0.0.1:9001\n"
                              "RUSTFS_CONSOLE_ENABLE=false\nRUSTFS_OBS_LOGGER_LEVEL=error\n")
                _run(["docker", "volume", "create", "--label",
                      "atlas-kubekit.owner=postgresql-backup-restore-smoke", rustfs_volume])
                rustfs_volume_created = True
                _run(["docker", "run", "--detach", "--name", rustfs_name,
                      "--label", "atlas-kubekit.owner=postgresql-backup-restore-smoke",
                      "--label", "atlas-kubekit.run=" + network,
                      "--network", network, "--network-alias", "atlas-e2e-rustfs",
                      "--env-file", str(env_path), "--mount",
                      f"type=volume,src={rustfs_volume},dst=/data",
                      "rustfs/rustfs:1.0.0"], timeout=30)
                rustfs_created = True
                rustfs_ip = _run(["docker", "inspect", "--format",
                                  "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                                  rustfs_name], timeout=20).stdout.strip()
                import ipaddress
                try:
                    if not ipaddress.ip_address(rustfs_ip).is_private:
                        raise ValueError()
                except ValueError:
                    raise RuntimeError("temporary RustFS container has no private network address") from None
                local_s3_config = json.loads(s3_config_path.read_text(encoding="utf-8"))
                local_s3_config["endpoint"] = "http://" + rustfs_ip + ":9000"
                s3_config_path.write_text(json.dumps(local_s3_config, separators=(",", ":")),
                                          encoding="utf-8")
            _start_database(source_name, "atlas-pg-source", network, source_password_file,
                            cert_directory, "atlas_source")
            _start_database(target_name, "atlas-pg-target", network, target_password_file,
                            cert_directory)
            build_context = directory / "runner-build"
            build_context.mkdir(mode=0o700)
            dockerfile = "FROM postgres:16-alpine\nRUN apk add --no-cache age python3 ca-certificates && mkdir -p /root/.postgresql && chmod 0700 /root/.postgresql\n"
            (build_context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
            _run(["docker", "build", "--tag", runner_image, "--file",
                  str(build_context / "Dockerfile"), str(build_context)], timeout=600)
            created_image = True
            runner_mounts = ["--mount", f"type=bind,src={ROOT},dst=/workspace,readonly",
                             "--mount", f"type=bind,src={ca_cert},dst=/root/.postgresql/root.crt,readonly",
                             "--mount", f"type=bind,src={source_password_file},dst=/run/source-password,readonly",
                             "--mount", f"type=bind,src={target_password_file},dst=/run/target-password,readonly"]
            if args.s3_config_file:
                s3_config_path = Path(args.s3_config_file).expanduser()
                if s3_config_path.is_symlink() or s3_config_path.stat().st_mode & 0o077:
                    raise RuntimeError("S3 E2E configuration file is not private")
                s3_config_path = s3_config_path.resolve(strict=True)
                runner_mounts.extend(("--mount",
                                      f"type=bind,src={s3_config_path},dst=/run/s3-config.json,readonly"))
            elif args.local_rustfs:
                runner_mounts.extend(("--mount",
                                      f"type=bind,src={s3_config_path},dst=/run/s3-config.json,readonly"))
            if args.stop_source_before_restore:
                isolation_directory = directory / "e1-source-isolation-request"
                isolation_directory.mkdir(mode=0o700)
                confirmation_file = directory / "e1-source-isolation-confirmed"
                _write_secret(confirmation_file, "")
                runner_mounts.extend(("--mount", f"type=bind,src={isolation_directory},"
                                      "dst=/run/e1-request",
                                      "--mount", f"type=bind,src={confirmation_file},"
                                      "dst=/run/e1-confirmed,readonly"))
            _run(["docker", "run", "--detach", "--name", runner_name,
                  "--label", "atlas-kubekit.owner=postgresql-backup-restore-smoke",
                  "--label", "atlas-kubekit.run=" + network, "--network", network,
                  *runner_mounts,
                  "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=128m",
                  runner_image, "sleep", "infinity"])
            seed = ("CREATE TABLE inventory (id integer PRIMARY KEY, sku text UNIQUE NOT NULL, "
                    "quantity integer NOT NULL CONSTRAINT inventory_quantity_check CHECK (quantity > 0)); "
                    "CREATE SCHEMA atlas_kubekit; "
                    "CREATE TABLE atlas_kubekit.restore_verification_probe "
                    "(probe_id text PRIMARY KEY, probe_value text NOT NULL); "
                    "INSERT INTO inventory VALUES (1, 'known-a', 3), (2, 'known-b', 4);")
            # Seed through a private passfile; never put either generated password in argv.
            seed_driver = (
                "import os, pathlib, subprocess; p=pathlib.Path('/tmp/seed.pgpass'); "
                "p.write_text('atlas-pg-source:5432:atlas_source:atlas:'+pathlib.Path('/run/source-password').read_text()+'\\n'); "
                "p.chmod(0o600); e={k:v for k,v in os.environ.items() if not k.startswith('PG')}; "
                "e.update(PGPASSFILE=str(p),PGSSLMODE='verify-full'); "
                "r=subprocess.run(['psql','--no-psqlrc','--no-password','--host',os.environ['SOURCE_HOST'],'--port','5432','--username','atlas','--dbname','atlas_source','--command',os.environ['SEED_SQL']],env=e); "
                "raise SystemExit(r.returncode)"
            )
            _run(["docker", "exec", "--env", "SOURCE_HOST=atlas-pg-source", "--env", "SEED_SQL=" + seed,
                  runner_name, "python3", "-c", seed_driver], timeout=30)
            inside_args = ["--inside", "--source-password-file", "/run/source-password",
                           "--target-password-file", "/run/target-password",
                           "--state-directory", "/tmp/atlas-pg-smoke"]
            if args.s3_config_file or args.local_rustfs:
                inside_args.extend(("--s3-config-file", "/run/s3-config.json"))
            if args.protection_runtime_cli:
                inside_args.append("--protection-runtime-cli")
            if args.stop_source_before_restore:
                inside_args.extend(("--stop-source-before-restore", "--source-isolation-request",
                                    "/run/e1-request", "--source-isolation-confirmation",
                                    "/run/e1-confirmed"))
            command = ["docker", "exec", "--env", "PYTHONPATH=/workspace", runner_name,
                       "python3", "/workspace/tests/e2e/postgresql_backup_restore_smoke.py",
                       *inside_args]
            if args.stop_source_before_restore:
                acceptance = _run_with_source_isolation(
                    command, source_container_name=source_name, runner_name=runner_name,
                    request_directory=isolation_directory,
                    confirmation_file=confirmation_file, timeout=240,
                )
            else:
                acceptance = _run(command, timeout=240)
            print(acceptance.stdout.strip())
            print("Owned PostgreSQL containers, temporary network and runner image were isolated from existing Docker services.")
        finally:
            if rustfs_created:
                _run(["docker", "rm", "--force", rustfs_name], timeout=20, check=False)
            for name in (runner_name, target_name, source_name):
                _run(["docker", "rm", "--force", name], timeout=20, check=False)
            if network_created:
                _run(["docker", "network", "rm", network], timeout=20, check=False)
            if rustfs_volume_created:
                _run(["docker", "volume", "rm", rustfs_volume], timeout=20, check=False)
            if created_image:
                _run(["docker", "image", "rm", runner_image], timeout=30, check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
