# SPDX-License-Identifier: MIT
"""Host process entrypoint for the durable P3 schedule worker."""
from datetime import datetime, timezone
import argparse
from threading import Event
import signal

from .runtime_factory import create_local_scheduler_worker


def parser():
    result = argparse.ArgumentParser(description="Run the Atlas KubeKit backup scheduler")
    result.add_argument("--policy-dir", required=True)
    result.add_argument("--protection-history-dir", required=True)
    result.add_argument("--profile-dir", required=True)
    result.add_argument("--protection-artifact-dir", required=True)
    result.add_argument("--schedule-dir", required=True)
    result.add_argument("--kubeconfig", default="/etc/kubernetes/admin.conf")
    result.add_argument("--control-target")
    result.add_argument("--ssh-identity")
    result.add_argument("--ssh-config")
    result.add_argument("--interval-seconds", type=int, default=5)
    return result


def main(argv=None, *, worker_factory=create_local_scheduler_worker):
    args = parser().parse_args(argv)
    worker = worker_factory(
        policy_directory=args.policy_dir,
        history_directory=args.protection_history_dir,
        profile_directory=args.profile_dir,
        artifact_directory=args.protection_artifact_dir,
        schedule_directory=args.schedule_dir,
        kubeconfig=args.kubeconfig, control_target=args.control_target,
        ssh_identity=args.ssh_identity, ssh_config=args.ssh_config,
        clock=lambda: datetime.now(timezone.utc),
    )
    stopped = Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stopped.set())
    signal.signal(signal.SIGINT, lambda _signum, _frame: stopped.set())
    worker.run_forever(stopped, interval_seconds=args.interval_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
