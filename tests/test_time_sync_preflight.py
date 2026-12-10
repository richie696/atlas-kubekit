"""Phase 2 must distinguish a running time service from synchronized clocks."""

from pathlib import Path
import subprocess
import unittest

from tests.shell import BASH


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/deploy/time-sync.sh"
PHASE2 = ROOT / "02-deploy-cluster.sh"


class TimeSyncPreflightTests(unittest.TestCase):
    def run_bash(self, program):
        return subprocess.run(
            [BASH, "-c", program, "test", str(HELPER)],
            capture_output=True,
            text=True,
        )

    def test_waits_for_ntp_sync_and_reports_success(self):
        result = self.run_bash(
            r'''
source "$1"
marker="$(mktemp)"
trap 'rm -f "$marker"' EXIT
run() {
  if [ -s "$marker" ]; then printf 'yes\n'; else printf 'no\n'; fi
  printf x >> "$marker"
}
sleep() { :; }
die() { printf '[ERROR] %s\n' "$*" >&2; exit 42; }
atlas_deploy_require_time_sync cp1 2
printf 'calls=%s\n' "$(wc -c < "$marker" | tr -d ' ')"
'''
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cp1 clock is synchronized", result.stdout)
        self.assertIn("calls=2", result.stdout)

    def test_refuses_kubeadm_preflight_when_clock_never_synchronizes(self):
        result = self.run_bash(
            r'''
source "$1"
run() { printf 'no\n'; }
sleep() { :; }
die() { printf '[ERROR] %s\n' "$*" >&2; exit 42; }
atlas_deploy_require_time_sync cp1 3
'''
        )
        self.assertEqual(result.returncode, 42)
        self.assertIn("cp1 clock is not synchronized after 6 seconds", result.stderr)
        self.assertIn("rerun phase 2 before kubeadm bootstrap", result.stderr)

    def test_rejects_unbounded_or_malformed_attempt_counts(self):
        result = self.run_bash(
            r'''
source "$1"
run() { printf 'yes\n'; }
die() { printf '[ERROR] %s\n' "$*" >&2; exit 42; }
atlas_deploy_require_time_sync cp1 0
'''
        )
        self.assertEqual(result.returncode, 42)
        self.assertIn("Invalid time-sync preflight attempt count", result.stderr)

    def test_phase2_distributes_the_preflight_helper_to_peer_nodes_before_use(self):
        source = PHASE2.read_text()
        self.assertIn('install -m 644 "$DEPLOY_RUNTIME_DIR/"*.sh "$LIB/deploy/"', source)
        self.assertLess(source.index('install -m 644 "$DEPLOY_RUNTIME_DIR/"*.sh "$LIB/deploy/"'),
                        source.index('scp "${SSH_OPTS[@]}" -r "$LIB/deploy"'))
        self.assertLess(source.index('for n in "${K8S_NODES[@]}"; do atlas_deploy_require_time_sync'),
                        source.index('stage cp1 init-cluster.sh'))


if __name__ == "__main__":
    unittest.main()
