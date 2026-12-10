# SPDX-License-Identifier: MIT
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.longhorn_restore_request import read_restore_request


REQUEST = {
    "schemaVersion": "longhorn-pvc-restore-request/v1beta1",
    "clusterIdentity": "source-cluster-0001", "recoveryPointId": "rp-volume-01",
    "restoreRequestId": "restore-try-01", "catalogTargetId": "offsite-a",
    "restoreTargetId": "restore-cluster-02",
    "targetNamespace": "recovered", "targetPvcName": "inventory-copy",
    "storageClassName": "longhorn", "replicaCount": 2, "isolated": True,
}


class LonghornRestoreRequestTest(unittest.TestCase):
    def test_reads_valid_immutable_restore_request(self):
        parsed = read_restore_request(REQUEST)
        self.assertEqual((parsed.restore_request_id, parsed.target_pvc_name,
                          parsed.replica_count, parsed.isolated),
                         ("restore-try-01", "inventory-copy", 2, True))

    def test_rejects_unknown_fields_invalid_replicas_and_non_isolated_targets(self):
        invalid = dict(REQUEST, host="arbitrary.example")
        with self.assertRaises(OperationError):
            read_restore_request(invalid)
        for value in (dict(REQUEST, replicaCount=True), dict(REQUEST, replicaCount=6),
                      dict(REQUEST, restoreRequestId="attempt-01"),
                      dict(REQUEST, isolated=False),
                      dict(REQUEST, targetNamespace="bad..namespace"),
                      dict(REQUEST, targetPvcName="-invalid")):
            with self.subTest(value=value), self.assertRaises(OperationError):
                read_restore_request(value)


if __name__ == "__main__":
    unittest.main()
