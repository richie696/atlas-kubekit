# SPDX-License-Identifier: MIT
"""Interactive, non-echoing management for local protection profiles."""
import getpass
import sys

from ..models import OperationError
from ..adapters.kubernetes import Kubernetes
from ..protection.age_identity_store import AgePrivateIdentityStore
from ..protection.control_plane_restore_target import ControlPlaneRestoreTargetStore
from ..protection.control_plane_source_target import ControlPlaneSourceTargetStore
from ..protection.control_plane_source_fence import ControlPlaneSourceFenceStore
from ..protection.postgresql_restore_target import PostgreSQLRestoreTargetStore
from ..protection.postgresql_restore_verification import PostgreSQLRestoreVerificationStore
from ..protection.reference_store import ProtectedReferenceStore
from ..protection.longhorn_target_registry import LonghornBackupTargetRegistry
from ..protection.longhorn_restore_target import LonghornRestoreClusterRegistry
from ..protection.longhorn_restore_verification import LonghornRestoreVerificationStore


def perform(args, tr):
    if args.action != "protection-profile-save" or not args.profile_kind:
        raise OperationError("ops.protection.invalid")
    store = ProtectedReferenceStore(args.profile_dir)
    kind = args.profile_kind
    if kind in ("s3-credential", "postgresql-credential"):
        reference = args.profile_reference
        if not reference:
            raise OperationError("ops.protection.reference_invalid")
        if not sys.stdin.isatty():
            raise OperationError("ops.protection.profile_tty_required")
        if kind == "s3-credential":
            access_key = getpass.getpass(tr("ops.protection.profile_access_key") + ": ")
            secret_key = getpass.getpass(tr("ops.protection.profile_secret_key") + ": ")
            session_token = getpass.getpass(tr("ops.protection.profile_session_token_optional") + ": ")
            store.save_s3_credential(reference, access_key=access_key,
                                     secret_key=secret_key, session_token=session_token)
        else:
            username = input(tr("ops.protection.profile_username") + ": ").strip()
            password = getpass.getpass(tr("ops.protection.profile_password") + ": ")
            store.save_postgresql_credential(reference, username=username, password=password)
        print(tr("ops.protection.profile_saved", reference))
        return 0

    if kind == "postgresql-source":
        store.save_postgresql_source(
            args.profile_reference,
            host=args.profile_host,
            port=args.profile_port,
            credential_ref=args.profile_credential_ref,
            tls_ca_path=args.profile_tls_ca_path,
        )
        reference = args.profile_reference
    elif kind == "age-recipient":
        store.save_age_recipient(args.profile_reference, recipient=args.profile_recipient)
        reference = args.profile_reference
    elif kind == "s3-target":
        store.save_target(
            args.profile_target_id,
            endpoint=args.profile_endpoint,
            bucket=args.profile_bucket,
            region=args.profile_region,
            credential_ref=args.profile_credential_ref,
            allow_private_http=args.profile_private_http,
        )
        reference = args.profile_target_id
    elif kind == "postgresql-restore-target":
        if not args.profile_isolated:
            raise OperationError("ops.protection.postgresql_config")
        PostgreSQLRestoreTargetStore(args.profile_dir).save(
            args.profile_target_id,
            host=args.profile_host,
            port=args.profile_port,
            credential_ref=args.profile_credential_ref,
            tls_ca_path=args.profile_tls_ca_path,
            isolated=True,
        )
        reference = args.profile_target_id
    elif kind == "postgresql-restore-verification":
        rules = PostgreSQLRestoreVerificationStore.read_registration_file(
            args.profile_verification_file, args.profile_target_id)
        PostgreSQLRestoreVerificationStore(args.profile_dir).save(args.profile_target_id, rules)
        reference = args.profile_target_id
    elif kind == "longhorn-restore-verification":
        rules = LonghornRestoreVerificationStore.read_registration_file(
            args.profile_verification_file, args.profile_target_id,
            args.profile_recovery_point_id)
        LonghornRestoreVerificationStore(args.profile_dir).save(
            args.profile_target_id, args.profile_recovery_point_id, rules)
        reference = args.profile_target_id + "/" + args.profile_recovery_point_id
    elif kind == "control-plane-restore-target":
        if not args.profile_isolated:
            raise OperationError("ops.protection.control_plane_config")
        ControlPlaneRestoreTargetStore(args.profile_dir).save(
            args.profile_target_id,
            host=args.profile_control_plane_host,
            ssh_user=args.profile_ssh_user,
            ssh_port=args.profile_ssh_port,
            host_key_fingerprint=args.profile_host_key_fingerprint,
            ssh_identity_file=args.profile_ssh_identity_file,
            api_vip=args.profile_api_vip,
            isolated=True,
        )
        reference = args.profile_target_id
    elif kind == "control-plane-source-target":
        ControlPlaneSourceTargetStore(args.profile_dir).save(
            args.profile_target_id, args.profile_source_cluster_identity,
            host=args.profile_control_plane_host,
            ssh_user=args.profile_ssh_user,
            ssh_port=args.profile_ssh_port,
            host_key_fingerprint=args.profile_host_key_fingerprint,
            ssh_identity_file=args.profile_ssh_identity_file,
            api_vip=args.profile_api_vip,
        )
        reference = args.profile_target_id
    elif kind == "control-plane-source-fence":
        ControlPlaneSourceFenceStore(args.profile_dir).register(
            args.profile_source_cluster_identity, args.profile_target_id, args.profile_fence_asset_id,
            args.profile_fence_signer_key_file)
        reference = args.profile_target_id
    elif kind == "longhorn-target":
        api = Kubernetes(args.kubeconfig, args.control_target, args.ssh_identity, args.ssh_config)
        registration = LonghornBackupTargetRegistry(store).register_current_cluster(
            args.profile_target_id, args.profile_longhorn_backup_target_name, api)
        print(tr("ops.protection.longhorn_profile_saved", registration["targetId"],
                 registration["clusterIdentity"], registration["backupTargetName"]))
        return 0
    elif kind == "longhorn-restore-target":
        api = Kubernetes(args.kubeconfig, args.control_target, args.ssh_identity, args.ssh_config)
        registration = LonghornRestoreClusterRegistry(store).register_current_cluster(
            args.profile_target_id, api)
        print(tr("ops.protection.longhorn_restore_target_saved",
                 registration["restoreTargetId"], registration["clusterIdentity"]))
        return 0
    elif kind == "age-private-identity":
        AgePrivateIdentityStore(args.profile_dir).register(
            args.profile_reference, args.profile_identity_file
        )
        reference = args.profile_reference
    else:
        raise OperationError("ops.protection.invalid")
    print(tr("ops.protection.profile_saved", reference))
    return 0
