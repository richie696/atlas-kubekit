# SPDX-License-Identifier: MIT
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_request import read_request


class ControlPlaneRestoreRequestTest(unittest.TestCase):
    def setUp(self):
        self.request = {
            "schemaVersion": "control-plane-restore-request/v1beta1",
            "clusterIdentity": "cluster-lab-0001",
            "recoveryPointId": "point-01",
            "restoreRequestId": "restore-cp-01",
            "restoreTargetId": "cp-dr-isolated-01",
        }

    def test_reads_exact_public_request(self):
        self.assertEqual(read_request(self.request), self.request)

    def test_rejects_unknown_missing_invalid_and_non_restore_ids(self):
        for value in (
            dict(self.request, host="10.0.0.1"),
            {key: item for key, item in self.request.items() if key != "restoreTargetId"},
            dict(self.request, restoreRequestId="drill-01"),
            dict(self.request, clusterIdentity="bad identity"),
        ):
            with self.subTest(value=value), self.assertRaises(OperationError):
                read_request(value)


if __name__ == "__main__":
    unittest.main()
