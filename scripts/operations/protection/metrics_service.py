# SPDX-License-Identifier: MIT
"""Host process entrypoint for the private M1 metrics exporter."""
import argparse
import signal

from ..adapters.private_wsgi_server import serve_private_wsgi
from ..adapters.prometheus_wsgi import SystemdCredentialToken
from .metrics_runtime_factory import create_local_protection_metrics_app


def parser():
    result = argparse.ArgumentParser(description="Run the private Atlas KubeKit metrics exporter")
    result.add_argument("--bind-address", required=True)
    result.add_argument("--port", type=int, default=9811)
    result.add_argument("--policy-dir", required=True)
    result.add_argument("--protection-history-dir", required=True)
    result.add_argument("--profile-dir", required=True)
    return result


def main(argv=None, *, app_factory=create_local_protection_metrics_app,
         server=serve_private_wsgi):
    args = parser().parse_args(argv)
    application = app_factory(
        policy_directory=args.policy_dir,
        history_directory=args.protection_history_dir,
        restore_history_directory=args.protection_history_dir,
        profile_directory=args.profile_dir,
        bearer_token_provider=SystemdCredentialToken(),
    )
    server(application, args.bind_address, args.port)
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda _signum, _frame: (_ for _ in ()).throw(KeyboardInterrupt()))
    raise SystemExit(main())
