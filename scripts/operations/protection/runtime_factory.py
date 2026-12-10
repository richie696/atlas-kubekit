# SPDX-License-Identifier: MIT
"""Construct the shared local runtime used by manual and scheduled execution."""
from ..reporting import private_directory
from ..adapters.kubernetes import Kubernetes
from .policy import PolicyStore
from .run_history import RunHistory
from .reference_backup_provider import ReferenceBackupEngineProvider
from .reference_store import ProtectedReferenceStore
from .longhorn_target_registry import LonghornBackupTargetRegistry
from .runtime_composition import PolicyBackupRuntime, S3RecoveryPointPublisherFactory
from .scheduler import PolicyRuntimeScheduledBackupExecutor, ScheduleStore
from .scheduler_worker import BackupSchedulerWorker


def create_local_runtime(*, policy_directory, history_directory, profile_directory,
                         artifact_directory, kubeconfig="/etc/kubernetes/admin.conf",
                         control_target=None, ssh_identity=None, ssh_config=None):
    """Build one runtime graph; callers share this constructor for U1 and P3."""
    policies = PolicyStore(policy_directory)
    history = RunHistory(history_directory)
    references = ProtectedReferenceStore(profile_directory)
    api = Kubernetes(kubeconfig, control_target, ssh_identity, ssh_config)
    engines = ReferenceBackupEngineProvider(
        references, private_directory(artifact_directory), longhorn_api=api,
        longhorn_targets=LonghornBackupTargetRegistry(references))
    return PolicyBackupRuntime(
        policies, history, engines, references, S3RecoveryPointPublisherFactory())


def create_local_scheduler_worker(*, policy_directory, history_directory, profile_directory,
                                  artifact_directory, schedule_directory, clock,
                                  kubeconfig="/etc/kubernetes/admin.conf", control_target=None,
                                  ssh_identity=None, ssh_config=None):
    """Build P3 around the same runtime and pinned policy snapshots used by U1."""
    runtime = create_local_runtime(
        policy_directory=policy_directory,
        history_directory=history_directory,
        profile_directory=profile_directory,
        artifact_directory=artifact_directory,
        kubeconfig=kubeconfig, control_target=control_target,
        ssh_identity=ssh_identity, ssh_config=ssh_config,
    )
    schedules = ScheduleStore(schedule_directory)
    executor = PolicyRuntimeScheduledBackupExecutor(runtime)
    return BackupSchedulerWorker(schedules, runtime.policies.list, executor, clock)
