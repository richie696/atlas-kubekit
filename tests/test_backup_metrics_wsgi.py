# SPDX-License-Identifier: MIT
from wsgiref.util import setup_testing_defaults
from pathlib import Path
import tempfile
import unittest

from scripts.operations.adapters.prometheus_wsgi import (
    PrometheusMetricsWSGI, SystemdCredentialToken,
)


class PrometheusMetricsWSGITest(unittest.TestCase):
    @staticmethod
    def request(application, *, method="GET", path="/metrics", query="",
                authorization="Bearer " + "a" * 48):
        environ = {}
        setup_testing_defaults(environ)
        environ.update(REQUEST_METHOD=method, PATH_INFO=path, QUERY_STRING=query,
                       HTTP_AUTHORIZATION=authorization)
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = dict(headers)

        body = b"".join(application(environ, start_response))
        return captured, body

    def test_metrics_are_exposed_only_at_get_metrics(self):
        calls = []
        app = PrometheusMetricsWSGI(
            lambda: calls.append(True) or "atlas_backup_expected 1\n",
            bearer_token_provider=lambda: "a" * 48,
        )

        response, body = self.request(app)

        self.assertEqual(response["status"], "200 OK")
        self.assertEqual(body, b"atlas_backup_expected 1\n")
        self.assertEqual(response["headers"]["Content-Type"],
                         "text/plain; version=0.0.4; charset=utf-8")
        self.assertEqual(response["headers"]["Cache-Control"], "no-store")
        self.assertEqual(response["headers"]["Content-Length"], str(len(body)))
        self.assertEqual(calls, [True])

    def test_unknown_path_does_not_collect_or_echo_path(self):
        calls = []
        app = PrometheusMetricsWSGI(lambda: calls.append(True) or "",
                                    bearer_token_provider=lambda: "a" * 48)

        response, body = self.request(app, path="/debug?token=private")

        self.assertEqual(response["status"], "404 Not Found")
        self.assertEqual(body, b"")
        self.assertEqual(calls, [])

    def test_methods_and_query_parameters_are_rejected_before_collection(self):
        calls = []
        app = PrometheusMetricsWSGI(lambda: calls.append(True) or "",
                                    bearer_token_provider=lambda: "a" * 48)

        method_response, method_body = self.request(app, method="POST")
        query_response, query_body = self.request(app, query="debug=true")

        self.assertEqual(method_response["status"], "405 Method Not Allowed")
        self.assertEqual(method_response["headers"]["Allow"], "GET")
        self.assertEqual(query_response["status"], "400 Bad Request")
        self.assertEqual(method_body, query_body, b"")
        self.assertEqual(calls, [])

    def test_provider_failure_returns_empty_503_without_leaking_error(self):
        def fail():
            raise RuntimeError("secret access key must not be exposed")

        response, body = self.request(PrometheusMetricsWSGI(
            fail, bearer_token_provider=lambda: "a" * 48))

        self.assertEqual(response["status"], "503 Service Unavailable")
        self.assertEqual(response["headers"]["Content-Length"], "0")
        self.assertEqual(body, b"")
        self.assertNotIn(b"secret access key", body)

    def test_invalid_provider_output_is_unavailable(self):
        for output in (None, "metric_without_newline"):
            with self.subTest(output=output):
                response, body = self.request(PrometheusMetricsWSGI(
                    lambda: output, bearer_token_provider=lambda: "a" * 48))
                self.assertEqual(response["status"], "503 Service Unavailable")
                self.assertEqual(body, b"")

    def test_provider_must_be_callable(self):
        with self.assertRaises(TypeError):
            PrometheusMetricsWSGI("not a provider", bearer_token_provider=lambda: "a" * 48)

    def test_bearer_is_required_and_checked_before_metrics_collection(self):
        calls = []
        app = PrometheusMetricsWSGI(lambda: calls.append(True) or "metric 1\n",
                                    bearer_token_provider=lambda: "a" * 48)
        for authorization in ("", "Bearer " + "b" * 48, "Basic " + "a" * 48):
            with self.subTest(authorization=authorization):
                response, body = self.request(app, authorization=authorization)
                self.assertEqual(response["status"], "401 Unauthorized")
                self.assertEqual(body, b"")
        self.assertEqual(calls, [])

    def test_missing_service_credential_fails_closed(self):
        app = PrometheusMetricsWSGI(lambda: "metric 1\n", bearer_token_provider=lambda: "")
        response, body = self.request(app)
        self.assertEqual(response["status"], "503 Service Unavailable")
        self.assertEqual(body, b"")

    def test_systemd_credential_file_requires_private_regular_file(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            path = Path(root) / "prometheus-bearer-token"
            path.write_text("a" * 48)
            path.chmod(0o600)
            token = SystemdCredentialToken(environ={"CREDENTIALS_DIRECTORY": root})
            self.assertEqual(token(), "a" * 48)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                token()


if __name__ == "__main__":
    unittest.main()
