# SPDX-License-Identifier: MIT
"""Regression contract for phase-one package interruption recovery."""
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PhaseOneDpkgRecoveryTest(unittest.TestCase):
    def test_interrupted_dpkg_configuration_is_resumed_before_apt_upgrade(self):
        source = (ROOT / "01-prepare-node.sh").read_text()
        recovery = source.index('if [ -n "$(dpkg --audit)" ]; then')
        configure = source.index("DEBIAN_FRONTEND=noninteractive dpkg --configure -a", recovery)
        update = source.index("atlas_apt update", recovery)
        full_upgrade = source.index("atlas_apt -y full-upgrade", recovery)
        self.assertLess(recovery, configure)
        self.assertLess(configure, update)
        self.assertLess(update, full_upgrade)
        supervise = source.index("systemd-run --unit=k8s-prepare-initial", source.index('if [ ! -e "$STATE_DIR/upgraded" ]'))
        self.assertLess(supervise, update)
        self.assertIn('if [ "${ATLAS_PHASE1_SUPERVISED:-}" != 1 ]; then', source)
        self.assertIn("ATLAS_PHASE1_SUPERVISED=1", source)

    def test_package_recovery_message_is_present_in_all_supported_locales(self):
        for locale in ("en", "zh_cn", "zh_tw"):
            catalog = json.loads((ROOT / "locales" / (locale + ".json")).read_text())
            self.assertTrue(catalog["messages"]["phase01.message.recover_dpkg"])
            self.assertTrue(catalog["messages"]["phase01.message.supervised_resume"])
            self.assertTrue(catalog["messages"]["phase01.error.systemd_run_missing"])

    def test_initial_boot_runtime_bundle_contains_network_module(self):
        from tests.e2e import proxmox_guest_prepare
        import io
        import tarfile
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "test.pub"
            key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIF8X3Vh9x3l7qZgQ5YXcw2aQlR1M5KY6XvB8fQ8B4mYh test\n")
            with tarfile.open(fileobj=io.BytesIO(proxmox_guest_prepare._bundle(key)), mode="r:gz") as archive:
                names = archive.getnames()
                self.assertIn("atlas-kubekit-050-c2-bootstrap/scripts/lib/network.sh", names)
                self.assertIn("atlas-kubekit-050-c2-bootstrap/scripts/lib/identity.sh", names)


if __name__ == "__main__":
    unittest.main()
