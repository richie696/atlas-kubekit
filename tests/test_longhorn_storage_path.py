# SPDX-License-Identifier: MIT
"""Safety invariants for Longhorn filesystem disk path reconciliation."""
import unittest
from unittest.mock import patch

from scripts.addons.longhorn_storage_path import DATA_DISK_NAME, inspect_cluster, plan, validate_path


TARGET = "/os_data/longhorn"
COUNTS_EMPTY = {"longhornPV": 0, "longhornPVC": 0, "volume": 0, "replica": 0, "engine": 0}


def node(name="w1", disks=None, disk_status=None):
    return {"metadata": {"name": name, "resourceVersion": "17"},
            "spec": {"disks": disks or {"default-disk": {
                "path": "/var/lib/longhorn", "allowScheduling": True,
                "diskType": "filesystem", "storageReserved": 0, "tags": []}}},
            "status": {"diskStatus": disk_status or {}}}


class LonghornStoragePathTest(unittest.TestCase):
    def test_path_is_absolute_normalized_and_shell_safe(self):
        self.assertEqual(validate_path("/os_data/longhorn/"), TARGET)
        for path in ("", "relative/path", "/", "/a/../b", "/a/./b", "/a//b", "/a;touch", "/a space"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_path(path)

    def test_adds_new_data_disk_and_preserves_old_disk_identity(self):
        previous = {"path": "/var/lib/longhorn", "allowScheduling": True,
                    "diskType": "filesystem", "storageReserved": 4096,
                    "diskDriver": "", "tags": ["legacy"], "evictionRequested": False,
                    "futureLonghornField": {"keep": True}}
        result = plan({"items": [node(disks={"default-disk": previous})]},
                      COUNTS_EMPTY, TARGET)
        change = result["nodes"][0]
        self.assertEqual(change["action"], "reconcile")
        self.assertEqual(change["diskName"], DATA_DISK_NAME)
        self.assertEqual(change["patch"]["metadata"]["resourceVersion"], "17")
        disks = change["patch"]["spec"]["disks"]
        self.assertEqual(disks["default-disk"]["path"], "/var/lib/longhorn")
        self.assertFalse(disks["default-disk"]["allowScheduling"])
        self.assertEqual(disks["default-disk"]["storageReserved"], 4096)
        self.assertEqual(disks["default-disk"]["tags"], ["legacy"])
        self.assertEqual(disks["default-disk"]["futureLonghornField"], {"keep": True})
        self.assertEqual(disks[DATA_DISK_NAME]["path"], TARGET)
        self.assertTrue(disks[DATA_DISK_NAME]["allowScheduling"])

    def test_healthy_target_with_legacy_disks_disabled_is_idempotent_with_data(self):
        item = node(disks={"old": {"path": "/var/lib/longhorn", "allowScheduling": False},
                           DATA_DISK_NAME: {"path": TARGET, "allowScheduling": True}},
                    disk_status={DATA_DISK_NAME: {"diskPath": TARGET,
                        "conditions": [{"type": "Ready", "status": "True"}]}})
        counts = {**COUNTS_EMPTY, "volume": 1, "replica": 1, "engine": 1}
        result = plan({"items": [item]}, counts, TARGET)
        self.assertEqual(result["nodes"][0]["action"], "unchanged")
        self.assertEqual(result["nodes"][0]["patch"], {})

    def test_refuses_reconfiguration_when_storage_objects_exist(self):
        counts = {**COUNTS_EMPTY, "longhornPV": 1}
        with self.assertRaisesRegex(ValueError, "storage objects exist"):
            plan({"items": [node()]}, counts, TARGET)

    def test_recovers_interrupted_spec_path_from_longhorn_status(self):
        item = node(disks={"old": {"path": TARGET, "allowScheduling": True}},
                    disk_status={"old": {"diskPath": "/var/lib/longhorn",
                                          "conditions": [{"type": "Ready", "status": "False"}]}})
        result = plan({"items": [item]}, COUNTS_EMPTY, TARGET)["nodes"][0]
        self.assertEqual(result["legacyDiskNames"], ["old"])
        self.assertEqual(result["patch"]["spec"]["disks"]["old"]["path"], "/var/lib/longhorn")
        self.assertEqual(result["diskName"], DATA_DISK_NAME)

    def test_refuses_to_reuse_reserved_data_disk_name_for_another_path(self):
        item = node(disks={"existing": {"path": TARGET, "allowScheduling": True},
                           DATA_DISK_NAME: {"path": "/different", "allowScheduling": True}},
                    disk_status={"existing": {"diskPath": TARGET,
                                               "conditions": [{"type": "Ready", "status": "True"}]}})
        with self.assertRaisesRegex(ValueError, "reserved disk name"):
            plan({"items": [item]}, COUNTS_EMPTY, TARGET)

    def test_refuses_unrecoverable_target_path_without_status_identity(self):
        item = node(disks={"existing": {"path": TARGET, "allowScheduling": True}})
        with self.assertRaisesRegex(ValueError, "cannot safely recover original path"):
            plan({"items": [item]}, COUNTS_EMPTY, TARGET)

    def test_rejects_duplicate_node_names_target_paths_and_invalid_inventory(self):
        with self.assertRaisesRegex(ValueError, "duplicate Longhorn node"):
            plan({"items": [node(), node()]}, COUNTS_EMPTY, TARGET)
        item = node(disks={"one": {"path": TARGET}, "two": {"path": TARGET}})
        with self.assertRaisesRegex(ValueError, "multiple Longhorn disks"):
            plan({"items": [item]}, COUNTS_EMPTY, TARGET)
        with self.assertRaisesRegex(ValueError, "invalid Longhorn storage inventory"):
            plan({"items": [node()]}, {**COUNTS_EMPTY, "engine": True}, TARGET)

    def test_rejects_empty_or_malformed_longhorn_node_list(self):
        for document in ({}, {"items": []}):
            with self.subTest(document=document), self.assertRaises(ValueError):
                plan(document, COUNTS_EMPTY, TARGET)

    def test_rejects_malformed_node_and_disk_status_records(self):
        malformed_nodes = [
            [None],
            [node(disk_status={"default-disk": "unexpected"})],
            [node(disks={DATA_DISK_NAME: {"path": TARGET}},
                  disk_status={DATA_DISK_NAME: {"diskPath": TARGET,
                                                "conditions": [None]}})],
        ]
        for items in malformed_nodes:
            with self.subTest(items=items), self.assertRaises(ValueError):
                plan({"items": items}, COUNTS_EMPTY, TARGET)

    def test_requires_resource_version_for_write_plan(self):
        item = node()
        del item["metadata"]["resourceVersion"]
        with self.assertRaisesRegex(ValueError, "missing Longhorn node resourceVersion"):
            plan({"items": [item]}, COUNTS_EMPTY, TARGET)

    @patch("scripts.addons.longhorn_storage_path.time.sleep")
    @patch("scripts.addons.longhorn_storage_path._kubectl_json")
    def test_waits_for_initial_disk_status_before_building_a_plan(self, kubectl_json, sleep):
        disks = {"default-disk": {"path": TARGET, "allowScheduling": True}}
        pending = node(disks=disks)
        pending["status"]["diskStatus"] = None
        ready = node(disks=disks, disk_status={"default-disk": {
            "diskPath": TARGET, "conditions": [{"type": "Ready", "status": "True"}],
        }})
        kubectl_json.side_effect = [
            {"items": []}, {"items": [pending]}, {"items": [node(disks=disks)]}, {"items": [ready]},
            *[{"items": []}] * 6,
        ]
        result = inspect_cluster(TARGET, wait_for_initial_disks=True)
        self.assertEqual(result["nodes"][0]["action"], "unchanged")
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(kubectl_json.call_count, 10)

    @patch("scripts.addons.longhorn_storage_path.time.monotonic", side_effect=[0, 120])
    @patch("scripts.addons.longhorn_storage_path._kubectl_json", return_value={"items": []})
    def test_initial_status_timeout_stops_before_reading_storage_inventory(self, kubectl_json, clock):
        with self.assertRaisesRegex(RuntimeError, "Timed out waiting"):
            inspect_cluster(TARGET, wait_for_initial_disks=True)
        kubectl_json.assert_called_once()


if __name__ == "__main__":
    unittest.main()
