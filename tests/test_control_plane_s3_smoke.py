# SPDX-License-Identifier: MIT
from datetime import datetime, timezone
from email.utils import format_datetime
import unittest
from unittest.mock import patch

from tests.e2e import control_plane_s3_backup_smoke as smoke


class Response:
    status = 200

    def __init__(self, date):
        self.headers = {"Date": date} if date is not None else {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class ControlPlaneS3SmokeClockTests(unittest.TestCase):
    def test_readiness_accepts_server_date_within_sigv4_skew_limit(self):
        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        date = format_datetime(now.replace(second=0, microsecond=0), usegmt=True)
        with patch.object(smoke, "urlopen", return_value=Response(date)) as opener:
            smoke._check_s3_readiness_and_clock("http://127.0.0.1:9000/", now=now)
        opener.assert_called_once_with("http://127.0.0.1:9000/health/ready", timeout=5)

    def test_readiness_rejects_stale_server_clock_before_signed_s3_operations(self):
        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        date = format_datetime(now.replace(hour=10), usegmt=True)
        with patch.object(smoke, "urlopen", return_value=Response(date)):
            with self.assertRaisesRegex(RuntimeError, "s3-clock-skew"):
                smoke._check_s3_readiness_and_clock("http://127.0.0.1:9000", now=now)

    def test_readiness_rejects_missing_date_and_non_ready_endpoint(self):
        with patch.object(smoke, "urlopen", return_value=Response(None)):
            with self.assertRaisesRegex(RuntimeError, "s3-readiness-failed"):
                smoke._check_s3_readiness_and_clock("http://127.0.0.1:9000")
        response = Response(format_datetime(datetime.now(timezone.utc), usegmt=True))
        response.status = 503
        with patch.object(smoke, "urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "s3-readiness-failed"):
                smoke._check_s3_readiness_and_clock("http://127.0.0.1:9000")


if __name__ == "__main__":
    unittest.main()
