# SPDX-License-Identifier: MIT
import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tests/e2e/postgresql_backup_restore_smoke.py"
SPEC = importlib.util.spec_from_file_location("postgresql_backup_restore_smoke", SCRIPT)
SMOKE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SMOKE)


class S3BucketSetupTests(unittest.TestCase):
    class RequestError(Exception):
        def __init__(self, status, code):
            self.status = status
            self.code = code

    class Store:
        def __init__(self, error=None):
            self.error = error
            self.calls = 0

        def create_bucket(self):
            self.calls += 1
            if self.error:
                raise self.error

    def test_creates_bucket_when_missing(self):
        store = self.Store()
        self.assertTrue(SMOKE._ensure_s3_bucket(store, self.RequestError))
        self.assertEqual(store.calls, 1)

    def test_accepts_only_explicit_bucket_already_exists_response(self):
        store = self.Store(self.RequestError(409, "precondition-failed"))
        self.assertFalse(SMOKE._ensure_s3_bucket(store, self.RequestError))
        self.assertEqual(store.calls, 1)

    def test_rejects_auth_and_unavailable_errors(self):
        for failure in (self.RequestError(403, "credential-rejected"),
                        self.RequestError(0, "unreachable")):
            with self.subTest(status=failure.status, code=failure.code):
                with self.assertRaisesRegex(RuntimeError, "bucket creation failed"):
                    SMOKE._ensure_s3_bucket(self.Store(failure), self.RequestError)


class S3ServerClockTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)

    def test_accepts_server_date_within_tolerance(self):
        SMOKE._validate_s3_server_clock(
            "Fri, 04 Dec 2026 10:14:59 GMT", now=self.now, max_skew_seconds=900
        )

    def test_rejects_large_skew_before_sigv4_request(self):
        with self.assertRaisesRegex(RuntimeError, "clock skew is 127800 seconds"):
            SMOKE._validate_s3_server_clock(
                "Wed, 02 Dec 2026 22:30:00 GMT", now=self.now
            )

    def test_rejects_missing_or_invalid_date(self):
        for value in (None, "not-a-date"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(RuntimeError, "Date header"):
                    SMOKE._validate_s3_server_clock(value, now=self.now)

    def test_rejects_naive_local_clock_reference(self):
        with self.assertRaisesRegex(ValueError, "must include a timezone"):
            SMOKE._validate_s3_server_clock(
                "Fri, 04 Dec 2026 10:00:00 GMT", now=datetime(2026, 12, 4, 10, 0)
            )


class S3BucketPreflightTests(unittest.TestCase):
    class Response:
        def __init__(self, status, date):
            self.status = status
            self.headers = {"Date": date} if date is not None else {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Store:
        def __init__(self, events):
            self.events = events
            self.calls = 0

        def create_bucket(self):
            self.calls += 1
            self.events.append("bucket-write")

    def setUp(self):
        self.now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)

    def test_checks_health_and_clock_before_creating_bucket(self):
        events = []
        store = self.Store(events)

        def open_health(url, timeout):
            self.assertEqual(url, "http://s3/health/ready")
            self.assertEqual(timeout, 2)
            events.append("health-check")
            return self.Response(200, "Fri, 04 Dec 2026 10:00:00 GMT")

        self.assertTrue(SMOKE._prepare_s3_bucket(
            store, S3BucketSetupTests.RequestError, "http://s3", opener=open_health,
            now=self.now,
        ))
        self.assertEqual(events, ["health-check", "bucket-write"])
        self.assertEqual(store.calls, 1)

    def test_clock_skew_fails_before_bucket_write(self):
        events = []
        store = self.Store(events)

        def open_health(_url, timeout):
            events.append("health-check")
            return self.Response(200, "Wed, 02 Dec 2026 22:30:00 GMT")

        with self.assertRaisesRegex(RuntimeError, "clock skew"):
            SMOKE._prepare_s3_bucket(
                store, S3BucketSetupTests.RequestError, "http://s3", opener=open_health,
                now=self.now,
            )
        self.assertEqual(events, ["health-check"])
        self.assertEqual(store.calls, 0)


    def test_retries_readiness_network_failure_before_bucket_write(self):
        events, waits = [], []
        store = self.Store(events)

        def open_health(_url, timeout):
            if not events:
                events.append("unready")
                raise OSError("transient network error")
            events.append("health-check")
            return self.Response(200, "Fri, 04 Dec 2026 10:00:00 GMT")

        self.assertTrue(SMOKE._prepare_s3_bucket(
            store, S3BucketSetupTests.RequestError, "http://s3", opener=open_health,
            sleep_fn=waits.append, max_attempts=2, now=self.now,
        ))
        self.assertEqual(events, ["unready", "health-check", "bucket-write"])
        self.assertEqual(waits, [1])

    def test_readiness_errors_do_not_create_bucket(self):
        store = self.Store([])
        with self.assertRaisesRegex(RuntimeError, "readiness check failed"):
            SMOKE._prepare_s3_bucket(
                store, S3BucketSetupTests.RequestError, "http://s3",
                opener=lambda *_args, **_kwargs: self.Response(503, None),
                now=self.now,
            )
        self.assertEqual(store.calls, 0)


class ProtectionRuntimeCliOptionTests(unittest.TestCase):
    def test_runtime_cli_requires_a_real_s3_e2e_target(self):
        with patch("sys.argv", [str(SCRIPT), "--confirm", "atlas-postgresql-e2e",
                                 "--protection-runtime-cli"]):
            with self.assertRaises(SystemExit) as raised:
                SMOKE.main()
        self.assertEqual(raised.exception.code, 2)

    def test_source_isolation_requires_formal_runtime_restore_path(self):
        with patch("sys.argv", [str(SCRIPT), "--confirm", "atlas-postgresql-e2e",
                                 "--stop-source-before-restore"]):
            with self.assertRaises(SystemExit) as raised:
                SMOKE.main()
        self.assertEqual(raised.exception.code, 2)


class PostgreSQLSourceIsolationTests(unittest.TestCase):
    class CompletedProcess:
        returncode = 0

        def poll(self):
            return 0

        def communicate(self):
            return "runner complete", ""

        def terminate(self):
            raise AssertionError("completed process should not be terminated")

    def _fixtures(self, root):
        request_directory = root / "e1-request"
        request_directory.mkdir(mode=0o700)
        request = request_directory / "requested"
        request.write_text("stop-this-e2e-source-before-restore\n", encoding="utf-8")
        request.chmod(0o600)
        confirmation_file = root / "e1-confirmed"
        confirmation_file.touch(mode=0o600)
        return request_directory, confirmation_file

    def test_host_stops_only_this_run_source_and_confirms_before_restore(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            if command[:2] == ["docker", "inspect"]:
                return SimpleNamespace(stdout="false\n", returncode=0)
            if command[:3] == ["docker", "exec", "atlas-kubekit-pg-e2e-012345abcdef-runner"]:
                return SimpleNamespace(stdout="", returncode=2)
            return SimpleNamespace(stdout="", returncode=0)

        with TemporaryDirectory() as temporary:
            request_directory, confirmation_file = self._fixtures(Path(temporary))
            result = SMOKE._run_with_source_isolation(
                ["docker", "exec", "runner", "python3", "smoke.py"],
                source_container_name="atlas-kubekit-pg-e2e-012345abcdef-source",
                runner_name="atlas-kubekit-pg-e2e-012345abcdef-runner",
                request_directory=request_directory, confirmation_file=confirmation_file,
                popen_factory=lambda *_args, **_kwargs: self.CompletedProcess(), run_fn=run,
                sleep_fn=lambda _delay: None,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(confirmation_file.read_text(encoding="utf-8"),
                             "source-stopped-and-unreachable\n")
        self.assertEqual(calls[0], ["docker", "stop",
                                    "atlas-kubekit-pg-e2e-012345abcdef-source"])
        self.assertEqual(calls[1], ["docker", "inspect", "--format", "{{.State.Running}}",
                                    "atlas-kubekit-pg-e2e-012345abcdef-source"])
        self.assertEqual(calls[2], ["docker", "exec",
                                    "atlas-kubekit-pg-e2e-012345abcdef-runner",
                                    "pg_isready", "--host", "atlas-pg-source", "--port", "5432"])

    def test_rejects_foreign_source_before_starting_process(self):
        with patch.object(SMOKE.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "only this E2E run"):
                SMOKE._run_with_source_isolation(
                    ["docker", "exec"], source_container_name="some-other-postgres",
                    runner_name="atlas-kubekit-pg-e2e-012345abcdef-runner",
                    request_directory=Path("/tmp/e1-request"),
                    confirmation_file=Path("/tmp/e1-confirmed"),
                )
        popen.assert_not_called()

    def test_refuses_to_continue_if_source_is_still_running_or_reachable(self):
        for state, probe_status, message in (("true\n", None, "did not stop"),
                                             ("false\n", 0, "unreachable")):
            with self.subTest(state=state, probe_status=probe_status):
                def run(command, **kwargs):
                    if command[:2] == ["docker", "inspect"]:
                        return SimpleNamespace(stdout=state, returncode=0)
                    return SimpleNamespace(stdout="", returncode=probe_status)

                with TemporaryDirectory() as temporary:
                    request_directory, confirmation_file = self._fixtures(Path(temporary))
                    with self.assertRaisesRegex(RuntimeError, message):
                        SMOKE._run_with_source_isolation(
                            ["docker", "exec"],
                            source_container_name="atlas-kubekit-pg-e2e-012345abcdef-source",
                            runner_name="atlas-kubekit-pg-e2e-012345abcdef-runner",
                            request_directory=request_directory,
                            confirmation_file=confirmation_file,
                            popen_factory=lambda *_args, **_kwargs: self.CompletedProcess(),
                            run_fn=run, sleep_fn=lambda _delay: None,
                        )


if __name__ == "__main__":
    unittest.main()
