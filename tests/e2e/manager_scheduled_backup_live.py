#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise 06 policy scheduling and the real daemon on the E0 management VM."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.operations.protection.reference_store import ProtectedReferenceStore
from scripts.operations.protection.run_history import RunHistory
from scripts.operations.protection.s3_recovery_points import (
    discover_recovery_points, retrieve_file_recovery_point,
)
from scripts.operations.protection.scheduler import ScheduleStore, _request_id
from tests.e2e.manager_recovery_catalog_fixture import load_config


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, input_text=None, timeout=30):
    result = subprocess.run(args, input=input_text, text=True, capture_output=True,
                            cwd=ROOT, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} failed with exit status {result.returncode}")
    return result.stdout


@contextmanager
def disposable_database(root, pg_bin, pg_share, marker):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    pwfile = root / "postgres-password"
    password = secrets.token_hex(24)
    pwfile.write_text(password + "\n", encoding="utf-8")
    cert, key = root / "server.crt", root / "server.key"
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", str(key), "-out", str(cert))
    key.chmod(0o600)
    data = root / "pgdata"
    run(str(pg_bin / "initdb"), "-D", str(data), "-L", str(pg_share),
        "--username=atlas", "--auth-local=trust", "--auth-host=scram-sha-256",
        "--pwfile", str(pwfile), "--no-locale", "--encoding=UTF8", timeout=60)
    pwfile.unlink()
    with (data / "postgresql.conf").open("a", encoding="utf-8") as config:
        config.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\n"
                     f"unix_socket_directories='{root}'\nssl=on\n"
                     f"ssl_cert_file='{cert}'\nssl_key_file='{key}'\n")
    (data / "pg_hba.conf").write_text(
        "local all all trust\nhostssl all all 127.0.0.1/32 scram-sha-256\n", encoding="utf-8")
    ctl = (str(pg_bin / "pg_ctl"), "-D", str(data), "-w", "-t", "20")
    try:
        run(*ctl, "-l", str(root / "postgres.log"), "start")
        sql = ("psql", "-X", "-v", "ON_ERROR_STOP=1", "-h", str(root), "-p", str(port),
               "-U", "atlas", "-d", "postgres")
        run(*sql, input_text="CREATE TABLE p3_marker (value text PRIMARY KEY);\n"
                             f"INSERT INTO p3_marker VALUES ('{marker}');\n")
        oid = run(*sql, "-Atc", "SELECT oid FROM pg_database WHERE datname=current_database()").strip()
        yield port, password, cert, oid
    finally:
        if (data / "postmaster.pid").exists():
            run(*ctl, "-m", "fast", "stop")


def owned_objects(store, prefixes):
    keys = []
    for prefix in prefixes:
        rows, token = store.list(prefix)
        require(token is None, "unexpected pagination in disposable S3 prefix")
        keys.extend(row.key for row in rows)
    return keys


def scheduled_backup(root, store, database, scope):
    port, password, ca, oid = database
    cluster, policy = f"p3-e0-{scope}", f"p3-live-{scope}"
    unit = f"atlas-p3-live-{scope}.service"
    prefixes = (f"requests/{cluster}/", f"{cluster}/{policy}/")
    require(not owned_objects(store, prefixes), "disposable S3 prefix is occupied")
    identity = root / "backup.agekey"
    run("age-keygen", "-o", str(identity))
    recipient = run("age-keygen", "-y", str(identity)).strip()
    profile, policies, schedule = (root / name for name in ("profile", "policies", "schedule"))
    history, artifacts = (root / name for name in ("history", "artifacts"))
    refs = ProtectedReferenceStore(profile)
    credential_ref, db_ref = "secret://s3/p3-live@v1", "secret://postgresql/p3-live@v1"
    source_ref, key_ref = "source://postgresql/p3-live@v1", "age/p3-live@v1"
    cfg = store.config
    refs.save_s3_credential(credential_ref, access_key=cfg.access_key, secret_key=cfg.secret_key)
    refs.save_target(cfg.target_id, endpoint=cfg.endpoint, bucket=cfg.bucket, region=cfg.region,
                     credential_ref=credential_ref, allow_private_http=True)
    refs.save_postgresql_credential(db_ref, username="atlas", password=password)
    refs.save_postgresql_source(source_ref, host="127.0.0.1", port=port,
                                credential_ref=db_ref, tls_ca_path=str(ca))
    refs.save_age_recipient(key_ref, recipient=recipient)

    cli = ("bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
           "--policy-dir", str(policies), "--schedule-dir", str(schedule),
           "--output-dir", str(root / "reports"))
    save = (*cli, "--protection-policy-save", "--policy-id", policy,
            "--policy-cluster-identity", cluster, "--policy-object-kind", "postgresql",
            "--policy-object-name", "postgres", "--policy-object-id", oid,
            "--policy-retention-count", "2", "--policy-target-id", cfg.target_id,
            "--policy-credential-ref", credential_ref, "--policy-source-config-ref", source_ref,
            "--policy-recovery-key-ref", key_ref, "--policy-period-seconds")
    sync = (*cli, "--protection-schedule-sync")
    schedules, runs = ScheduleStore(schedule), RunHistory(history)
    run(*save, "120")
    require(policy in run(*sync), "06 did not report the newly enabled policy")
    require(schedules.rows()[0]["periodSeconds"] == 120, "06 did not save the original period")
    run(*save, "60")
    run(*sync)
    rows = schedules.rows()
    require(len(rows) == 1 and rows[0]["enabled"] and rows[0]["periodSeconds"] == 60,
            "06 did not update the existing schedule in place")
    due = rows[0]["nextDueAt"]
    require(policy in run(*sync) and schedules.rows() == rows, "repeated 06 sync changed the plan")
    expected_request = _request_id(cluster, policy, due)
    systemctl = ("systemctl", "--user")
    run("systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}",
        f"--working-directory={ROOT}", "--property=RuntimeMaxSec=240s",
        sys.executable, "-m", "scripts.operations.protection.scheduler_service",
        "--policy-dir", str(policies), "--schedule-dir", str(schedule),
        "--profile-dir", str(profile), "--protection-history-dir", str(history),
        "--protection-artifact-dir", str(artifacts), "--interval-seconds", "2")
    try:
        print(f"Scheduled policy {policy}, due {due}", flush=True)
        require(not runs.list_all(), "backup started before the real schedule was due")
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            attempts = runs.attempts(cluster, expected_request)
            if attempts and attempts[-1]["status"] == "published" and not schedules.rows()[0]["pendingRequestId"]:
                break
            time.sleep(2)
        else:
            states = [(row["status"], row["errorCode"]) for row in runs.list_all()]
            raise RuntimeError(f"scheduled backup did not publish: {states}")

        run(*save, "60", "--policy-disabled")
        require(policy in run(*sync), "06 did not report the paused policy")
        rows = schedules.rows()
        require(len(rows) == 1 and not rows[0]["enabled"], "06 did not pause the policy")
        require(len(attempts) == 1 and attempts[0]["startedAt"] >= due,
                "unexpected number or timing of the scheduled attempts")
        points = discover_recovery_points(store, cluster)
        require(len(points) == 1, "expected exactly one S3 recovery point")
        point = points[0]
        for field in ("requestId", "runId", "recoveryPointId", "clusterIdentity", "policyId", "objectId"):
            require(point[field] == attempts[0][field], f"history and S3 disagree on {field}")
        _, encrypted = retrieve_file_recovery_point(store, point, root / "retrieved.age")
        dump = root / "retrieved.dump"
        run("age", "--decrypt", "-i", str(identity), "-o", str(dump), str(encrypted))
        require(f"marker-{scope}" in run("pg_restore", "--data-only", "--file=-", str(dump)),
                "the downloaded backup is missing the fixture row")
        next_due = datetime.fromisoformat(rows[0]["nextDueAt"].replace("Z", "+00:00"))
        print("Backup published and verified. Checking the paused policy across its next due time.", flush=True)
        time.sleep(max(0, (next_due - datetime.now(timezone.utc)).total_seconds()) + 5)
        require(run(*systemctl, "is-active", unit).strip() == "active", "worker stopped early")
        require(len(runs.list_all()) == 1 and len(discover_recovery_points(store, cluster)) == 1,
                "paused policy created a duplicate attempt or point")
        return {"result": "passed", "scheduledAt": due, "nextDuePassedWhilePaused": True,
                "artifactSha256": point["artifact"]["sha256"], "dataAt": point["dataAt"],
                **{field: point[field] for field in ("clusterIdentity", "policyId", "objectId", "requestId",
                                                     "runId", "recoveryPointId")}}
    finally:
        run(*systemctl, "stop", unit)
        for key in owned_objects(store, prefixes):
            store.delete(key)
        require(not owned_objects(store, prefixes), "disposable S3 objects remain")


def main():
    require(socket.gethostname().split(".")[0] == "atlas-050-manager" and os.geteuid() != 0,
            "run as the unprivileged E0 management VM user")
    require(run("timedatectl", "show", "-p", "NTPSynchronized", "--value").strip() == "yes",
            "management VM time is not synchronized")
    store = load_config("-")
    require(store.config.endpoint == "http://10.20.1.21:9000" and
            store.config.bucket == "atlas-e0-temporary", "unexpected E0 S3 target")
    scope = uuid4().hex
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="p3-", dir=ROOT.parent) as temporary:
        with disposable_database(Path(temporary), Path(sys.argv[1]), Path(sys.argv[2]),
                                 f"marker-{scope}") as database:
            report = scheduled_backup(Path(temporary), store, database, scope)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
