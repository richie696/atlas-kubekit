# SPDX-License-Identifier: MIT
"""Small WSGI adapter for exposing injected Prometheus exposition text."""
from http import HTTPStatus
import hmac
import os
from pathlib import Path
import re
import stat
from typing import Callable


def is_valid_bearer_token(value):
    """Validate the narrow token format shared by provisioning and request auth."""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{32,256}", value)


class PrometheusMetricsWSGI:
    """Expose one read-only scrape route without owning metrics collection.

    The provider returns a complete Prometheus text exposition. Storage, policy
    aggregation and server lifecycle remain outside this
    transport adapter.
    """

    def __init__(self, provider: Callable[[], str], *, bearer_token_provider):
        if not callable(provider):
            raise TypeError("metrics provider must be callable")
        if not callable(bearer_token_provider):
            raise TypeError("bearer token provider must be callable")
        self.provider = provider
        self.bearer_token_provider = bearer_token_provider

    @staticmethod
    def _response(start_response, status, body=b"", extra_headers=()):
        headers = [
            ("Content-Type", "text/plain; version=0.0.4; charset=utf-8"),
            ("Cache-Control", "no-store"),
            ("Content-Length", str(len(body))),
            *extra_headers,
        ]
        start_response(f"{status.value} {status.phrase}", headers)
        return [body]

    def __call__(self, environ, start_response):
        if environ.get("PATH_INFO") != "/metrics":
            return self._response(start_response, HTTPStatus.NOT_FOUND)
        if environ.get("QUERY_STRING", ""):
            return self._response(start_response, HTTPStatus.BAD_REQUEST)
        if environ.get("REQUEST_METHOD") != "GET":
            return self._response(
                start_response, HTTPStatus.METHOD_NOT_ALLOWED,
                extra_headers=(("Allow", "GET"),),
            )

        try:
            expected = self.bearer_token_provider()
        except Exception:
            return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE)
        if not is_valid_bearer_token(expected):
            return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE)
        authorization = environ.get("HTTP_AUTHORIZATION", "")
        provided = authorization[7:] if isinstance(authorization, str) \
            and authorization.startswith("Bearer ") else ""
        if not is_valid_bearer_token(provided) or not hmac.compare_digest(provided, expected):
            return self._response(
                start_response, HTTPStatus.UNAUTHORIZED,
                extra_headers=(("WWW-Authenticate", 'Bearer realm="Atlas KubeKit metrics"'),),
            )

        try:
            exposition = self.provider()
            if not isinstance(exposition, str) or (exposition and not exposition.endswith("\n")):
                raise ValueError("invalid metrics exposition")
            body = exposition.encode("utf-8")
        except Exception:
            # Keep provider failures out of HTTP responses and WSGI server logs.
            return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE)
        return self._response(start_response, HTTPStatus.OK, body)


class SystemdCredentialToken:
    """Read the exporter token from systemd's private credential directory."""

    def __init__(self, name="prometheus-bearer-token", environ=None):
        environ = os.environ if environ is None else environ
        directory = environ.get("CREDENTIALS_DIRECTORY", "")
        if not directory or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", name):
            raise ValueError("systemd credential is unavailable")
        self.path = Path(directory) / name

    def __call__(self):
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            with os.fdopen(descriptor, "rb") as stream:
                token = stream.read(258)
        except OSError:
            raise ValueError("systemd credential is unavailable") from None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077 or len(token) > 257):
            raise ValueError("systemd credential is invalid")
        try:
            value = token.decode("ascii")
        except UnicodeError:
            raise ValueError("systemd credential is invalid") from None
        if not is_valid_bearer_token(value):
            raise ValueError("systemd credential is invalid")
        return value
