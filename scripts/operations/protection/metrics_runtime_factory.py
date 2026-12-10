# SPDX-License-Identifier: MIT
"""Compose the local, read-only protection metrics provider."""
from ..adapters.prometheus_wsgi import PrometheusMetricsWSGI
from .backup_metrics import collect_protection_status, render_prometheus_metrics
from .policy import PolicyStore
from .restore_history import SQLiteRestoreOutcomeStore
from .run_history import RunHistory
from .s3_metrics_reader import S3RecoveryPointReader
from .reference_store import ProtectedReferenceStore


def create_local_protection_metrics_app(*, policy_directory, history_directory,
                                       restore_history_directory, profile_directory,
                                       bearer_token_provider, now=None):
    """Build one read-only WSGI app from the manager's registered protection state.

    Existing stores own their file permissions and validation. The S3 credential
    reference is resolved only inside the registered-target factory and never
    enters metric labels or exposition. HTTP server lifecycle and TLS remain the
    responsibility of the deployment adapter. Authentication is mandatory and
    its token source is supplied by the service credential adapter.
    """
    policies = PolicyStore(policy_directory)
    runs = RunHistory(history_directory)
    restores = SQLiteRestoreOutcomeStore(restore_history_directory)
    references = ProtectedReferenceStore(profile_directory)
    points = S3RecoveryPointReader(
        lambda policy: references.create(policy["targetId"], policy["credentialRef"])
    )

    def provide():
        summaries = collect_protection_status(
            policies, runs, points, restores, now=now,
        )
        return render_prometheus_metrics(summaries)

    return PrometheusMetricsWSGI(provide, bearer_token_provider=bearer_token_provider)
