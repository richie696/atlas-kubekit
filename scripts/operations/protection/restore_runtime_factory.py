# SPDX-License-Identifier: MIT
"""Assemble the local U5 restore graph from protected profiles and injected evidence rules."""
from ..reporting import private_directory
from .age_identity_store import AgePrivateIdentityStore
from .postgresql_restore_fetcher import ProfiledS3PostgreSQLArtifactFetcher
from .postgresql_restore_runtime import RegisteredPostgreSQLRestoreExecution
from .postgresql_restore_target import PostgreSQLRestoreTargetStore
from .postgresql_restore_verification import (
    PostgreSQLRestoreTargetVerifier, PostgreSQLRestoreVerificationStore,
)
from .reference_store import ProtectedReferenceStore
from .restore_history import SQLiteRestoreOutcomeStore
from .postgresql_restore_workflow import PostgreSQLRestoreWorkflow
from ..adapters.kubernetes import Kubernetes
from .longhorn_restore import LonghornPVCRestoreEngine
from .longhorn_restore_execution import LonghornPVCRestoreExecution
from .longhorn_restore_fetcher import ProfiledS3LonghornRecoveryPointFetcher
from .longhorn_restore_target import LonghornRestoreClusterRegistry
from .longhorn_target_registry import LonghornBackupTargetRegistry
from .longhorn_restore_workflow import LonghornPVCRestoreWorkflow
from .longhorn_restore_verification import (
    LonghornRestorePVCVerifier, LonghornRestoreVerificationStore,
)
from .control_plane_restore_fetcher import ProfiledS3ControlPlaneArtifactFetcher
from .control_plane_restore_artifact import ControlPlaneRestoreArtifactVerifier
from .control_plane_restore_engine import SSHControlPlaneRestoreEngine
from .control_plane_restore_execution import ControlPlaneRestoreExecution
from .control_plane_restore_materials import ControlPlaneRestoreMaterializer
from .control_plane_restore_target import ControlPlaneRestoreTargetStore
from .control_plane_restore_transport import ControlPlaneRestoreArtifactStager
from .control_plane_restore_verification import ControlPlaneRestoreAPIVerifier
from .control_plane_restore_workflow import ControlPlaneRestoreWorkflow
from .control_plane_restore_probe import ControlPlaneRestoreTargetProbe
from .control_plane_source_probe import (
    ControlPlaneSourceIsolationGate, ControlPlaneSourceIsolationProbe,
)
from .control_plane_source_target import ControlPlaneSourceTargetStore


def create_local_postgresql_restore_workflow(*, profile_directory, artifact_directory,
                                             history_directory, s3_target_id, verifier):
    """Build U5 using U2/D2/K1-V adapters; callers supply the reviewed evidence verifier."""
    profiles = ProtectedReferenceStore(profile_directory)
    target_store = PostgreSQLRestoreTargetStore(profile_directory)
    verification_rules = PostgreSQLRestoreVerificationStore(profile_directory)
    artifacts = ProfiledS3PostgreSQLArtifactFetcher(
        profiles, s3_target_id, private_directory(artifact_directory))
    execution = RegisteredPostgreSQLRestoreExecution(
        target_store,
        profiles,
        AgePrivateIdentityStore(profile_directory),
        private_directory(artifact_directory),
        verifier,
        SQLiteRestoreOutcomeStore(history_directory),
        verifier_factory=lambda target: PostgreSQLRestoreTargetVerifier(
            target, profiles, verification_rules.resolve(target.restore_target_id)),
    )
    return PostgreSQLRestoreWorkflow(artifacts, execution)


def create_local_longhorn_restore_workflow(*, profile_directory, history_directory,
                                          kubeconfig="/etc/kubernetes/admin.conf",
                                          control_target=None, ssh_identity=None, ssh_config=None,
                                          verifier=None):
    """Compose U2, L2 and K1-V with immutable target/recovery-point rules."""
    profiles = ProtectedReferenceStore(profile_directory)
    api = Kubernetes(kubeconfig, control_target, ssh_identity, ssh_config)
    engine = LonghornPVCRestoreEngine(
        api, LonghornRestoreClusterRegistry(profiles), LonghornBackupTargetRegistry(profiles))
    selected_verifier = verifier or LonghornRestorePVCVerifier(
        api, LonghornRestoreVerificationStore(profile_directory))
    execution = LonghornPVCRestoreExecution(
        engine, selected_verifier, SQLiteRestoreOutcomeStore(history_directory))
    points = ProfiledS3LonghornRecoveryPointFetcher(profiles)
    return LonghornPVCRestoreWorkflow(points, execution)


def create_local_control_plane_restore_workflow(*, profile_directory, artifact_directory,
                                                history_directory, s3_target_id, source_fence_evidence=None):
    """Compose C2 from registered S3/source/target/key references and pinned SSH adapters."""
    from ..adapters.pinned_ssh import PinnedSSH

    profiles = ProtectedReferenceStore(profile_directory)
    artifact_root = private_directory(artifact_directory)
    ssh = PinnedSSH()
    sources = ControlPlaneSourceTargetStore(profile_directory, offline=source_fence_evidence is not None)
    if source_fence_evidence is not None:
        from .control_plane_source_fence import ControlPlaneSourceFenceStore, SignedPhysicalSourceIsolationProbe
        source_probe = SignedPhysicalSourceIsolationProbe(
            ControlPlaneSourceFenceStore(profile_directory), source_fence_evidence)
    else:
        source_probe = ControlPlaneSourceIsolationProbe(ssh=ssh)
    source_gate = ControlPlaneSourceIsolationGate(sources, source_probe)
    target_probe = ControlPlaneRestoreTargetProbe(ssh=ssh)
    stager = ControlPlaneRestoreArtifactStager(ssh)
    materializer = ControlPlaneRestoreMaterializer(ssh)
    engine = SSHControlPlaneRestoreEngine(
        ssh, source_isolation_gate=source_gate, target_preflight=target_probe,
        stager=stager, materializer=materializer,
    )
    execution = ControlPlaneRestoreExecution(
        ControlPlaneRestoreTargetStore(profile_directory), engine,
        ControlPlaneRestoreAPIVerifier(ssh), SQLiteRestoreOutcomeStore(history_directory),
        artifact_verifier=ControlPlaneRestoreArtifactVerifier(
            AgePrivateIdentityStore(profile_directory), artifact_root,
        ),
        source_isolation_gate=source_gate, target_preflight=target_probe,
    )
    artifacts = ProfiledS3ControlPlaneArtifactFetcher(
        profiles, s3_target_id, artifact_root,
    )
    return ControlPlaneRestoreWorkflow(artifacts, execution)
