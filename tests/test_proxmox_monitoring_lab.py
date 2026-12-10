# SPDX-License-Identifier: MIT
"""Safety contract tests for the fixed monitoring-lab VM starter."""
import ast
import base64
import json
import re
import unittest
from unittest import mock

from tests.e2e import proxmox_monitoring_lab as lab


class ProxmoxMonitoringLabTest(unittest.TestCase):
    def test_inventory_is_exact_and_matches_cluster_roles(self):
        self.assertEqual([node["vmid"] for node in lab.INVENTORY], list(range(133, 141)))
        self.assertEqual([node["name"] for node in lab.INVENTORY], [
            "atlas-monitoring-lb1", "atlas-monitoring-lb2",
            "atlas-monitoring-cp1", "atlas-monitoring-cp2", "atlas-monitoring-cp3",
            "atlas-monitoring-w1", "atlas-monitoring-w2", "atlas-monitoring-w3",
        ])
        self.assertEqual(sum(node["memory"] for node in lab.INVENTORY), 47104)
        self.assertEqual([node["vmid"] for node in lab.CURRENT_050_INVENTORY], list(range(142, 149)))

    def test_remote_program_is_fixed_and_non_destructive(self):
        source = lab.remote_program("start").decode()
        ast.parse(source)
        encoded = re.search(r'base64\(\)\.b64decode\("([A-Za-z0-9+/=]+)"\)', source)
        if encoded is None:
            encoded = re.search(r'b64decode\("([A-Za-z0-9+/=]+)"\)', source)
        payload = json.loads(base64.b64decode(encoded.group(1)))
        self.assertEqual([node["vmid"] for node in payload["inventory"]], list(range(133, 141)))
        self.assertEqual([node["vmid"] for node in payload["currentInventory"]], list(range(142, 149)))
        self.assertEqual(payload["bridge"], "vmbr0")
        self.assertIn('["qm", "start", str(node["vmid"])]', source)
        for command in ("destroy", "reset", "stop", "set", "clone", "migrate"):
            self.assertNotIn('["qm", "' + command + '"', source)
        self.assertIn("resource-reserve-reached-partial-start-preserved", source)
        self.assertIn("vm-owner-or-role-mismatch", source)
        self.assertIn("verify_no_running_vm_address_conflicts()", source)
        self.assertIn('["qm", "list"]', source)
        self.assertIn('"guest-agent-unavailable-for-conflict-check:"', source)
        self.assertIn('"running-bridged-vm-has-no-address-for-conflict-check:"', source)
        self.assertIn('"monitoring-address-conflict-with-running-vms:"', source)
        self.assertIn('str(vmid) + "=" + address', source)
        self.assertIn('["qm", "shutdown", str(vmid), "--timeout", "120"]', source)
        self.assertNotIn('["qm", "stop", str(vmid)]', source)

    def test_start_requires_exact_confirmation_before_remote_execution(self):
        with mock.patch.object(lab.subprocess, "run") as run:
            with self.assertRaises(SystemExit) as failure:
                lab.main(["--start", "--confirm", "wrong"])
            self.assertEqual(failure.exception.code, 2)
            run.assert_not_called()

    def test_survey_addresses_are_bounded_to_lab_ipv4_hosts(self):
        self.assertEqual(lab.parse_survey_addresses([
            "10.20.1.50", "10.20.1.58",
        ]), ["10.20.1.50", "10.20.1.58"])
        for values in (
            [],
            ["10.20.2.50"],
            ["10.20.1.0"],
            ["10.20.1.255"],
            ["10.20.1.50", "10.20.1.50"],
            ["not-an-ip"],
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                lab.parse_survey_addresses(values)

    def test_survey_payload_is_explicitly_read_only_and_carries_candidates(self):
        source = lab.remote_program("survey", ["10.20.1.50", "10.20.1.58"]).decode()
        ast.parse(source)
        encoded = re.search(r'b64decode\("([A-Za-z0-9+/=]+)"\)', source)
        payload = json.loads(base64.b64decode(encoded.group(1)))
        self.assertEqual(payload["mode"], "survey")
        self.assertEqual(payload["candidateAddresses"], ["10.20.1.50", "10.20.1.58"])
        survey = source[source.index("def survey_addresses():"):source.index("\ndef inspect")]
        self.assertIn('["ping", "-n", "-c", "1", "-W", "1", "-I", bridge, address]', survey)
        self.assertIn('["ip", "-4", "neigh", "show", "to", address, "dev", bridge]', survey)
        self.assertIn('neighbor_status="resolution-incomplete"', survey)
        self.assertIn('"lladdr " in neighbor_text', survey)
        self.assertIn('"No response or neighbor entry does not prove an address is unused."', survey)
        for mutation in ('"qm", "start"', '"qm", "shutdown"', '"qm", "set"',
                         '"qm", "destroy"', '"ip", "addr", "add"'):
            self.assertNotIn(mutation, survey)

    def test_survey_rejects_invalid_address_before_remote_execution(self):
        with mock.patch.object(lab.subprocess, "run") as run:
            with self.assertRaises(SystemExit) as failure:
                lab.main(["--survey-addresses", "10.20.2.50"])
            self.assertEqual(failure.exception.code, 2)
            run.assert_not_called()

    def test_only_fixed_modes_can_build_remote_program(self):
        with self.assertRaises(ValueError):
            lab.remote_program("arbitrary")


if __name__ == "__main__":
    unittest.main()
