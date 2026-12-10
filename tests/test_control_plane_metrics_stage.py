from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ControlPlaneMetricsStageTests(unittest.TestCase):
    def test_metrics_helper_is_distributed_with_native_stages(self):
        source = (ROOT / "02-deploy-cluster.sh").read_text()
        stages = re.search(r"^STAGES=\(([^\n]*)\)", source, re.MULTILINE)
        self.assertIsNotNone(stages)
        self.assertIn("configure-control-plane-metrics.sh", stages.group(1).split())
        native_stage = (ROOT / "scripts/operations/native_stage.py").read_text()
        self.assertIn('"configure-control-plane-metrics.sh"', native_stage)

    def test_init_and_control_plane_join_invoke_metrics_helper(self):
        for relative in ("scripts/stages/init-cluster.sh", "scripts/stages/join-nodes.sh"):
            with self.subTest(stage=relative):
                source = (ROOT / relative).read_text()
                self.assertIn("configure-control-plane-metrics.sh", source)

    def test_resume_revalidates_metrics_after_kubeadm_init(self):
        source = (ROOT / "02-deploy-cluster.sh").read_text()
        self.assertIn(
            "stage cp1 configure-control-plane-metrics.sh '' \"${IP[cp1]}\"",
            source,
        )

    def test_metrics_readiness_allows_slow_static_pod_restarts(self):
        source = (ROOT / "scripts/stages/configure-control-plane-metrics.sh").read_text()
        self.assertIn("deadline=$((SECONDS + 300))", source)


if __name__ == "__main__":
    unittest.main()
