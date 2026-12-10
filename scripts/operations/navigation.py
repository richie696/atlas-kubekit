# SPDX-License-Identifier: MIT
"""Navigation groups collect input; domain commands validate and execute."""
import argparse
from .commands.changes import CAPABILITIES
from .changes.plans import MONITORING_RULE_CAPABILITIES
from .capabilities import monitoring_node_network

GROUPS = (
    ("materials", ("materials-prepare", "materials-verify", "materials-import")),
    ("inspect", ("report", "security-check", "diagnostics", "monitoring-inspect", "monitoring-coverage", "monitoring-observer-status",
                  "monitoring-observer-install", "monitoring-observer-remove")),
    (
        "configuration",
        ("config-template", "config-check", "config-import", "config-export", "config-drift"),
    ),
    (
        "changes",
        (
            "change-plan",
            "change-continue",
            "change-apply",
            "change-status",
            "lock-status",
            "lock-recover",
        ),
    ),
    (
        "backup",
        (
            "backup-plan",
            "backup-create",
            "backup-verify",
            "restore-plan",
            "restore-execute",
            "restore-rehearse",
            "protection-status",
            "protection-profile-save",
            "control-plane-restore-preflight",
            "control-plane-restore",
            "control-plane-source-isolation-preflight",
            "protection-postgresql-restore",
            "protection-longhorn-restore",
            "protection-policy-save",
            "protection-policy-show",
            "protection-policy-list",
            "protection-backup-run",
            "protection-schedule-sync",
            "protection-scheduler-service-install",
            "protection-scheduler-service-status",
            "protection-scheduler-service-remove",
            "protection-metrics-service-install",
            "protection-metrics-service-status",
            "protection-metrics-service-remove",
            "recovery-points-list",
            "recovery-point-fetch",
            "protection-retention-preview",
            "protection-retention-execute",
        ),
    ),
)


def ask(tr, key, current=None):
    value = input(tr("ops.prompt.value", tr(key), "" if current is None else str(current))).strip()
    return None if value == "-" else value or current


def select(tr, choices, label):
    print("\n" + tr(label))
    for index, (_, key) in enumerate(choices, 1):
        print(str(index) + ") " + tr(key))
    print("0) " + tr("common.menu.exit"))
    answer = input(tr("common.menu.choice") + ": ").strip()
    if answer == "0":
        return None
    if not answer.isdigit() or not 1 <= int(answer) <= len(choices):
        print(tr("ops.error.choice"))
        return False
    return choices[int(answer) - 1][0]


def connection(args, tr):
    for field in ("control_target", "kubeconfig", "ssh_config", "ssh_identity"):
        setattr(args, field, ask(tr, "ops.cli." + field, getattr(args, field)))


def configure(args, tr):
    action = args.action
    if action == "recovery-points-list":
        args.recovery_cluster_identity = ask(
            tr, "ops.protection.cluster_identity", args.recovery_cluster_identity
        )
        kind = select(
            tr,
            (("all", "ops.protection.all_kinds"),) + tuple(
                (value, "ops.protection.kind." + value)
                for value in ("control-plane", "persistentvolumeclaim", "postgresql")
            ),
            "ops.protection.object_kind",
        )
        if not kind:
            return False
        args.recovery_object_kind = None if kind == "all" else kind
        for field, key in (
            ("recovery_object_id", "object_id"),
            ("recovery_namespace", "namespace"),
            ("recovery_object_name", "object_name"),
            ("recovery_at_or_before", "data_at_or_before"),
        ):
            setattr(args, field, ask(tr, "ops.protection." + key, getattr(args, field)))
        return bool(args.recovery_cluster_identity)
    if action == "recovery-point-fetch":
        args.recovery_cluster_identity = ask(
            tr, "ops.protection.cluster_identity", args.recovery_cluster_identity
        )
        args.recovery_point_id = ask(
            tr, "ops.protection.recovery_point_id", args.recovery_point_id
        )
        args.recovery_destination = ask(
            tr, "ops.protection.recovery_destination", args.recovery_destination
        )
        return bool(args.recovery_cluster_identity and args.recovery_point_id
                    and args.recovery_destination)
    if action.startswith("protection-policy-"):
        args.policy_dir = ask(tr, "ops.cli.policy_dir", args.policy_dir)
        if action == "protection-policy-show":
            args.policy_id = ask(tr, "ops.protection.policy_id", args.policy_id)
            args.policy_cluster_identity = ask(
                tr, "ops.protection.cluster_identity_optional", args.policy_cluster_identity
            )
        elif action == "protection-policy-save":
            for field in ("policy_id", "policy_cluster_identity", "policy_object_id", "policy_object_name",
                          "policy_period_seconds", "policy_retention_count", "policy_target_id",
                          "policy_credential_ref"):
                setattr(args, field, ask(tr, "ops.protection." + field.removeprefix("policy_"),
                                         getattr(args, field)))
            args.policy_object_kind = select(
                tr,
                tuple((kind, "ops.protection.kind." + kind) for kind in (
                    "control-plane", "persistentvolumeclaim", "postgresql")),
                "ops.protection.object_kind",
            )
            if not args.policy_object_kind:
                return False
            args.policy_namespace = (
                ask(tr, "ops.protection.namespace", args.policy_namespace)
                if args.policy_object_kind == "persistentvolumeclaim" else None
            )
            args.policy_source_config_ref = (
                ask(tr, "ops.protection.source_config_ref", args.policy_source_config_ref)
                if args.policy_object_kind == "postgresql" else None
            )
            args.policy_recovery_key_ref = (
                ask(tr, "ops.protection.recovery_key_ref", args.policy_recovery_key_ref)
                if args.policy_object_kind in ("control-plane", "postgresql") else None
            )
            try:
                args.policy_period_seconds = int(args.policy_period_seconds)
                args.policy_retention_count = int(args.policy_retention_count)
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            state = select(
                tr,
                (("enabled", "ops.protection.enabled"), ("disabled", "ops.protection.disabled")),
                "ops.protection.policy_state",
            )
            if state is None or state is False:
                return False
            args.policy_disabled = state == "disabled"
        return True
    if action == "protection-backup-run":
        args.policy_dir = ask(tr, "ops.cli.policy_dir", args.policy_dir) or args.policy_dir
        args.profile_dir = ask(tr, "ops.cli.profile_dir", args.profile_dir) or args.profile_dir
        args.policy_cluster_identity = ask(
            tr, "ops.protection.cluster_identity", args.policy_cluster_identity
        )
        args.policy_id = ask(tr, "ops.protection.policy_id", args.policy_id)
        args.request_id = ask(tr, "ops.protection.request_id_optional", args.request_id)
        return bool(args.policy_cluster_identity and args.policy_id)
    if action == "protection-profile-save":
        args.profile_dir = ask(tr, "ops.cli.profile_dir", args.profile_dir) or args.profile_dir
        args.profile_kind = select(tr, tuple((kind, "ops.protection.profile." + kind)
            for kind in ("s3-credential", "postgresql-credential", "postgresql-source",
                         "age-recipient", "s3-target", "postgresql-restore-target",
                         "control-plane-restore-target", "control-plane-source-target",
                         "age-private-identity",
                         "postgresql-restore-verification",
                         "longhorn-restore-verification", "longhorn-target",
                         "longhorn-restore-target", "control-plane-source-fence")),
                         "ops.protection.profile_kind")
        if not args.profile_kind:
            return False
        if args.profile_kind not in ("s3-target", "postgresql-restore-target",
                                     "control-plane-restore-target",
                                     "control-plane-source-target",
                                     "control-plane-source-fence",
                                     "longhorn-target", "longhorn-restore-target",
                                     "postgresql-restore-verification",
                                     "longhorn-restore-verification"):
            args.profile_reference = ask(tr, "ops.protection.profile_reference", args.profile_reference)
        if args.profile_kind == "postgresql-source":
            args.profile_host = ask(tr, "ops.protection.profile_host", args.profile_host)
            try:
                args.profile_port = int(ask(tr, "ops.protection.profile_port", args.profile_port))
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            args.profile_credential_ref = ask(
                tr, "ops.protection.credential_ref", args.profile_credential_ref)
            args.profile_tls_ca_path = ask(
                tr, "ops.protection.profile_tls_ca_path_optional", args.profile_tls_ca_path)
        elif args.profile_kind == "age-recipient":
            args.profile_recipient = ask(
                tr, "ops.protection.profile_recipient", args.profile_recipient)
        elif args.profile_kind == "s3-target":
            for field, key in (("profile_target_id", "target_id"), ("profile_endpoint", "profile_endpoint"),
                               ("profile_bucket", "profile_bucket"), ("profile_region", "profile_region"),
                               ("profile_credential_ref", "credential_ref")):
                setattr(args, field, ask(tr, "ops.protection." + key, getattr(args, field)))
            private_http = select(tr, (("no", "ops.protection.profile.no"),
                                       ("yes", "ops.protection.profile.yes")),
                                  "ops.protection.profile_private_http")
            if private_http is None or private_http is False:
                return False
            args.profile_private_http = private_http == "yes"
        elif args.profile_kind == "postgresql-restore-target":
            args.profile_target_id = ask(
                tr, "ops.protection.target_id", args.profile_target_id)
            args.profile_host = ask(tr, "ops.protection.profile_host", args.profile_host)
            try:
                args.profile_port = int(ask(
                    tr, "ops.protection.profile_port", args.profile_port))
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            args.profile_credential_ref = ask(
                tr, "ops.protection.credential_ref", args.profile_credential_ref)
            args.profile_tls_ca_path = ask(
                tr, "ops.protection.profile_tls_ca_path_optional", args.profile_tls_ca_path)
            isolated = select(tr, (("no", "ops.protection.profile.no"),
                                   ("yes", "ops.protection.profile.yes")),
                              "ops.protection.profile_isolated")
            if isolated != "yes":
                return False
            args.profile_isolated = True
        elif args.profile_kind == "control-plane-restore-target":
            args.profile_target_id = ask(
                tr, "ops.protection.target_id", args.profile_target_id)
            args.profile_control_plane_host = ask(
                tr, "ops.protection.profile_control_plane_host",
                args.profile_control_plane_host)
            args.profile_ssh_user = ask(
                tr, "ops.protection.profile_ssh_user", args.profile_ssh_user)
            try:
                args.profile_ssh_port = int(ask(
                    tr, "ops.protection.profile_ssh_port", args.profile_ssh_port))
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            args.profile_host_key_fingerprint = ask(
                tr, "ops.protection.profile_host_key_fingerprint",
                args.profile_host_key_fingerprint)
            args.profile_ssh_identity_file = ask(
                tr, "ops.protection.profile_ssh_identity_file",
                args.profile_ssh_identity_file)
            args.profile_api_vip = ask(
                tr, "ops.protection.profile_api_vip", args.profile_api_vip)
            isolated = select(tr, (("no", "ops.protection.profile.no"),
                                   ("yes", "ops.protection.profile.yes")),
                              "ops.protection.profile_isolated")
            if isolated != "yes":
                return False
            args.profile_isolated = True
        elif args.profile_kind == "postgresql-restore-verification":
            args.profile_target_id = ask(tr, "ops.protection.target_id", args.profile_target_id)
            args.profile_verification_file = ask(
                tr, "ops.protection.profile_verification_file", args.profile_verification_file)
        elif args.profile_kind == "longhorn-restore-verification":
            args.profile_target_id = ask(tr, "ops.protection.target_id", args.profile_target_id)
            args.profile_recovery_point_id = ask(
                tr, "ops.protection.profile_recovery_point_id", args.profile_recovery_point_id)
            args.profile_verification_file = ask(
                tr, "ops.protection.profile_verification_file", args.profile_verification_file)
        elif args.profile_kind == "longhorn-target":
            args.profile_target_id = ask(
                tr, "ops.protection.target_id", args.profile_target_id)
            args.profile_longhorn_backup_target_name = ask(
                tr, "ops.protection.profile_longhorn_backup_target_name",
                args.profile_longhorn_backup_target_name)
            connection(args, tr)
        elif args.profile_kind == "longhorn-restore-target":
            args.profile_target_id = ask(
                tr, "ops.protection.target_id", args.profile_target_id)
            connection(args, tr)
        elif args.profile_kind == "control-plane-source-target":
            args.profile_target_id = ask(tr, "ops.protection.target_id", args.profile_target_id)
            args.profile_source_cluster_identity = ask(
                tr, "ops.protection.profile_source_cluster_identity",
                args.profile_source_cluster_identity)
            args.profile_control_plane_host = ask(
                tr, "ops.protection.profile_source_control_plane_host",
                args.profile_control_plane_host)
            args.profile_ssh_user = ask(tr, "ops.protection.profile_source_ssh_user",
                                        args.profile_ssh_user)
            try:
                args.profile_ssh_port = int(ask(
                    tr, "ops.protection.profile_ssh_port", args.profile_ssh_port))
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            args.profile_host_key_fingerprint = ask(
                tr, "ops.protection.profile_source_host_key_fingerprint",
                args.profile_host_key_fingerprint)
            args.profile_ssh_identity_file = ask(
                tr, "ops.protection.profile_ssh_identity_file", args.profile_ssh_identity_file)
            args.profile_api_vip = ask(tr, "ops.protection.profile_source_api_vip",
                                       args.profile_api_vip)
        elif args.profile_kind == "control-plane-source-fence":
            args.profile_target_id = ask(tr, "ops.protection.target_id", args.profile_target_id)
            args.profile_source_cluster_identity = ask(
                tr, "ops.protection.profile_source_cluster_identity", args.profile_source_cluster_identity)
            args.profile_fence_asset_id = ask(tr, "ops.protection.profile_fence_asset_id", args.profile_fence_asset_id)
            args.profile_fence_signer_key_file = ask(
                tr, "ops.protection.profile_fence_signer_key_file", args.profile_fence_signer_key_file)
        elif args.profile_kind == "age-private-identity":
            args.profile_identity_file = ask(
                tr, "ops.protection.profile_identity_file", args.profile_identity_file)
        return True
    if action == "control-plane-restore-preflight":
        args.profile_dir = ask(tr, "ops.cli.profile_dir", args.profile_dir) or args.profile_dir
        args.control_plane_restore_target_id = ask(
            tr, "ops.cli.control_plane_restore_target_id", args.control_plane_restore_target_id
        )
        return bool(args.control_plane_restore_target_id)
    if action == "control-plane-source-isolation-preflight":
        args.profile_dir = ask(tr, "ops.cli.profile_dir", args.profile_dir) or args.profile_dir
        args.control_plane_source_cluster_identity = ask(
            tr, "ops.protection.profile_source_cluster_identity",
            args.control_plane_source_cluster_identity)
        args.control_plane_source_target_id = ask(
            tr, "ops.cli.control_plane_source_target_id",
            args.control_plane_source_target_id)
        if not (args.control_plane_source_cluster_identity and args.control_plane_source_target_id):
            return False
        args.control_plane_source_fence_evidence = ask(
            tr, "ops.cli.control_plane_source_fence_evidence",
            getattr(args, "control_plane_source_fence_evidence", None))
        return True
    if action == "control-plane-restore":
        for field, key in (("profile_dir", "profile_dir"),
                           ("protection_artifact_dir", "protection_artifact_dir"),
                           ("protection_history_dir", "protection_history_dir")):
            setattr(args, field, ask(tr, "ops.cli." + key, getattr(args, field))
                    or getattr(args, field))
        args.control_plane_restore_request_file = ask(
            tr, "ops.cli.control_plane_restore_request_file",
            args.control_plane_restore_request_file)
        args.control_plane_restore_s3_target_id = ask(
            tr, "ops.cli.control_plane_restore_s3_target_id",
            args.control_plane_restore_s3_target_id)
        if not (args.control_plane_restore_request_file and args.control_plane_restore_s3_target_id):
            return False
        args.control_plane_source_fence_evidence = ask(
            tr, "ops.cli.control_plane_source_fence_evidence",
            getattr(args, "control_plane_source_fence_evidence", None))
        return True
    if action == "protection-postgresql-restore":
        for field, key in (("profile_dir", "profile_dir"),
                           ("protection_artifact_dir", "protection_artifact_dir"),
                           ("protection_history_dir", "protection_history_dir")):
            setattr(args, field, ask(tr, "ops.cli." + key, getattr(args, field))
                    or getattr(args, field))
        args.postgresql_restore_request_file = ask(
            tr, "ops.cli.postgresql_restore_request_file", args.postgresql_restore_request_file)
        args.postgresql_restore_s3_target_id = ask(
            tr, "ops.cli.postgresql_restore_s3_target_id", args.postgresql_restore_s3_target_id)
        return bool(args.postgresql_restore_request_file
                    and args.postgresql_restore_s3_target_id)
    if action == "protection-longhorn-restore":
        for field, key in (("profile_dir", "profile_dir"),
                           ("protection_artifact_dir", "protection_artifact_dir"),
                           ("protection_history_dir", "protection_history_dir")):
            setattr(args, field, ask(tr, "ops.cli." + key, getattr(args, field))
                    or getattr(args, field))
        args.longhorn_restore_request_file = ask(
            tr, "ops.cli.longhorn_restore_request_file", args.longhorn_restore_request_file)
        args.longhorn_restore_s3_target_id = ask(
            tr, "ops.cli.longhorn_restore_s3_target_id", args.longhorn_restore_s3_target_id)
        return bool(args.longhorn_restore_request_file and args.longhorn_restore_s3_target_id)
    if action == "protection-schedule-sync":
        args.policy_dir = ask(tr, "ops.cli.policy_dir", args.policy_dir) or args.policy_dir
        args.schedule_dir = ask(tr, "ops.cli.schedule_dir", args.schedule_dir) or args.schedule_dir
        return True
    if action == "protection-scheduler-service-install":
        for field, key in (("policy_dir", "policy_dir"),
                           ("protection_history_dir", "protection_history_dir"),
                           ("profile_dir", "profile_dir"),
                           ("protection_artifact_dir", "protection_artifact_dir"),
                           ("schedule_dir", "schedule_dir")):
            setattr(args, field, ask(tr, "ops.cli." + key, getattr(args, field))
                    or getattr(args, field))
        return True
    if action == "protection-scheduler-service-remove":
        args.confirm = ask(tr, "ops.protection.scheduler_service_confirm", args.confirm)
        return True
    if action == "protection-metrics-service-install":
        for field, key in (("policy_dir", "policy_dir"),
                           ("protection_history_dir", "protection_history_dir"),
                           ("profile_dir", "profile_dir"),
                           ("metrics_bind_address", "metrics_bind_address")):
            setattr(args, field, ask(tr, "ops.cli." + key, getattr(args, field))
                    or getattr(args, field))
        try:
            args.metrics_port = int(ask(tr, "ops.cli.metrics_port", args.metrics_port))
        except (TypeError, ValueError):
            print(tr("ops.error.choice"))
            return False
        return bool(args.metrics_bind_address)
    if action == "protection-metrics-service-remove":
        args.confirm = ask(tr, "ops.protection.metrics_service_confirm", args.confirm)
        return True
    if action.startswith("protection-retention-"):
        args.policy_dir = ask(tr, "ops.cli.policy_dir", args.policy_dir) or args.policy_dir
        args.retention_plan_dir = ask(
            tr, "ops.cli.retention_plan_dir", args.retention_plan_dir
        ) or args.retention_plan_dir
        args.retention_cluster_identity = ask(
            tr, "ops.protection.cluster_identity", args.retention_cluster_identity
        )
        args.retention_policy_id = ask(
            tr, "ops.protection.policy_id", args.retention_policy_id
        )
        if action == "protection-retention-execute":
            args.retention_plan_id = ask(
                tr, "ops.protection.retention_plan_id", args.retention_plan_id
            )
            args.retention_confirm = ask(
                tr, "ops.protection.retention_confirm", args.retention_confirm
            )
        return bool(args.retention_cluster_identity and args.retention_policy_id
                    and (action != "protection-retention-execute"
                         or (args.retention_plan_id and args.retention_confirm)))
    if action.startswith("materials-"):
        if action == "materials-prepare":
            args.config = ask(tr, "ops.cli.config", args.config)
        else:
            args.materials = ask(tr, "ops.cli.materials", args.materials)
            args.material_id = ask(tr, "ops.cli.material_id", args.material_id)
            if action == "materials-import":
                args.confirm = ask(tr, "ops.cli.confirm")
        return True
    if action in ("diagnostics", "protection-status", "monitoring-inspect", "monitoring-coverage") or action.startswith(("change-", "lock-")):
        connection(args, tr)
    if action in ("monitoring-inspect", "monitoring-coverage"):
        args.prometheus_url = ask(tr, "ops.monitoring.url", args.prometheus_url)
    if action == "monitoring-coverage":
        args.monitoring_scope_file = ask(tr, "ops.monitoring.coverage_scope_file", args.monitoring_scope_file)
        args.observer_state_directory = ask(tr, "ops.monitoring.observer_directory",
                                            args.observer_state_directory)
    if action == "monitoring-observer-status":
        args.observer_state_directory = ask(tr, "ops.monitoring.observer_directory", args.observer_state_directory)
    if action == "monitoring-observer-install":
        args.observer_name = ask(tr, "ops.monitoring.observer_name", args.observer_name)
        target = select(tr, (("http", "ops.monitoring.observer_http"),
                             ("dns", "ops.monitoring.observer_dns")), "ops.monitoring.observer_target")
        if not target:
            return False
        if target == "http":
            args.observer_url = ask(tr, "ops.monitoring.observer_url", args.observer_url)
            args.observer_ca_file = ask(tr, "ops.monitoring.observer_ca_file", args.observer_ca_file)
            args.observer_dns_server = args.observer_dns_name = None
            args.observer_dns_expected = None
        else:
            args.observer_url = None
            args.observer_ca_file = None
            args.observer_dns_server = ask(tr, "ops.monitoring.observer_dns_server", args.observer_dns_server)
            args.observer_dns_name = ask(tr, "ops.monitoring.observer_dns_name", args.observer_dns_name)
            expected = ask(tr, "ops.monitoring.observer_dns_expected_list", None)
            args.observer_dns_expected = expected.split() if expected else None
            try:
                args.observer_dns_port = int(ask(tr, "ops.monitoring.observer_dns_port", args.observer_dns_port))
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
        args.observer_state_directory = ask(tr, "ops.monitoring.observer_directory", args.observer_state_directory)
        args.observer_wecom_endpoint_file = ask(tr, "ops.monitoring.observer_wecom_file", args.observer_wecom_endpoint_file)
        try:
            args.observer_interval = int(ask(tr, "ops.monitoring.observer_interval", args.observer_interval))
            args.observer_fail_after = int(ask(tr, "ops.monitoring.observer_fail_after", args.observer_fail_after))
            args.observer_recover_after = int(ask(tr, "ops.monitoring.observer_recover_after", args.observer_recover_after))
        except (TypeError, ValueError):
            print(tr("ops.error.choice"))
            return False
    if action == "monitoring-observer-remove":
        args.observer_name = ask(tr, "ops.monitoring.observer_name", args.observer_name)
        args.confirm = ask(tr, "ops.monitoring.observer_remove_confirm")
    if action.startswith("config-"):
        if action == "config-export":
            args.config = None
            args.profile_name = ask(tr, "ops.cli.profile_name", args.profile_name)
        elif action != "config-template":
            args.config = ask(tr, "ops.cli.config", args.config)
        if action in ("config-template", "config-export"):
            args.export_file = ask(tr, "ops.cli.export_file", args.export_file)
        if action == "config-import":
            args.expected_revision = ask(tr, "ops.cli.expected_revision", args.expected_revision)
        if action == "config-drift":
            args.sudo = True
            args.ssh_config = ask(tr, "ops.cli.ssh_config", args.ssh_config)
            args.ssh_identity = ask(tr, "ops.cli.ssh_identity", args.ssh_identity)
    elif action == "change-plan":
        args.operation = select(
            tr,
            tuple((name, "ops.operation." + name.replace("-", "_")) for name in CAPABILITIES),
            "ops.cli.operation",
        )
        if not args.operation:
            return False
        args.config = ask(tr, "ops.cli.config", args.config)
        if args.operation == "monitoring-resource-remove":
            kinds = CAPABILITIES[args.operation].RESOURCE_KINDS
            args.monitoring_resource_kind = select(
                tr, tuple((name, "ops.monitoring.resource_kind." + name) for name in kinds),
                "ops.monitoring.resource_kind")
            if not args.monitoring_resource_kind:
                return False
            args.monitoring_resource_namespace = ask(
                tr, "ops.monitoring.resource_namespace", args.monitoring_resource_namespace)
            args.monitoring_resource_name = ask(
                tr, "ops.monitoring.resource_name", args.monitoring_resource_name)
        elif args.operation in ("lb-stats", "monitoring-lb"):
            args.stats_cidr = ask(tr, "ops.cli.stats_cidr", args.stats_cidr or "")
        elif args.operation == "security-finalize":
            print(tr("ops.security.handoff_guide"))
            args.retained_user = ask(tr, "ops.cli.retained_user", args.retained_user)
        elif args.operation == "registry-configure":
            args.registry = ask(tr, "ops.cli.registry", args.registry)
            args.ca_file = ask(tr, "ops.cli.ca_file", args.ca_file)
        elif args.operation == "node-maintenance":
            args.node = ask(tr, "ops.cli.node", args.node)
            args.maintenance_action = select(
                tr,
                tuple(
                    (name, "ops.maintenance." + name) for name in ("cordon", "drain", "uncordon")
                ),
                "ops.cli.maintenance_action",
            )
            args.delete_emptydir = False
        elif args.operation == "cluster-upgrade":
            args.to_version = ask(tr, "ops.cli.to_version", args.to_version)
            args.delete_emptydir = False
        elif args.operation == "component-upgrade":
            args.to_version = ask(tr, "ops.cli.to_version", args.to_version)
            args.chart = ask(tr, "ops.cli.chart", args.chart)
        elif args.operation == "protection-register":
            args.evidence_file = ask(tr, "ops.cli.evidence_file", args.evidence_file)
        elif args.operation == "monitoring-email-diagnostics":
            for field in ("namespace", "release", "alertmanager_name", "alertmanager_version",
                          "relay_image", "relay_auth_secret", "relay_auth_key"):
                name = "monitoring_" + field
                setattr(args, name, ask(tr, "ops.monitoring." + field, getattr(args, name)))
            args.monitoring_email_receiver = ask(tr, "ops.monitoring.email_receiver", args.monitoring_email_receiver)
            for field in ("smtp_host", "email_sender", "email_recipient", "email_username",
                          "email_secret", "email_secret_key"):
                name = "monitoring_" + field
                setattr(args, name, ask(tr, "ops.monitoring." + field, getattr(args, name)))
            try:
                args.monitoring_smtp_port = int(ask(tr, "ops.monitoring.smtp_port", args.monitoring_smtp_port))
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            args.monitoring_severity = select(tr, tuple((item, "ops.monitoring.severity." + item)
                for item in ("critical", "warning", "info")), "ops.monitoring.severity")
            if not args.monitoring_severity:
                return False
            args.monitoring_notification_language = select(tr, tuple(
                (item, "ops.monitoring.notification_language." + item.casefold())
                for item in ("zh_CN", "zh_TW", "en")), "ops.monitoring.notification_language")
            if not args.monitoring_notification_language:
                return False
            args.monitoring_loki_endpoint = ask(tr, "ops.monitoring.loki_endpoint", args.monitoring_loki_endpoint or "")
            if args.monitoring_loki_endpoint:
                for field, default in (("monitoring_log_before_seconds", 300), ("monitoring_log_after_seconds", 60),
                                       ("monitoring_log_max_lines", 20), ("monitoring_log_max_message_bytes", 8192)):
                    raw = ask(tr, "ops.monitoring." + field.removeprefix("monitoring_"),
                              getattr(args, field, default))
                    try:
                        setattr(args, field, int(raw))
                    except (TypeError, ValueError):
                        print(tr("ops.error.choice"))
                        return False
                args.monitoring_grafana_explore_url = ask(
                    tr, "ops.monitoring.grafana_explore_url", args.monitoring_grafana_explore_url or "")
                if args.monitoring_grafana_explore_url:
                    args.monitoring_loki_datasource_uid = ask(
                        tr, "ops.monitoring.loki_datasource_uid", args.monitoring_loki_datasource_uid or "")
                    try:
                        args.monitoring_grafana_org_id = int(ask(
                            tr, "ops.monitoring.grafana_org_id", args.monitoring_grafana_org_id))
                    except (TypeError, ValueError):
                        print(tr("ops.error.choice"))
                        return False
        elif args.operation == "monitoring-email":
            for field in ("namespace", "release", "alertmanager_name", "alertmanager_version", "smtp_host",
                          "email_sender", "email_recipient", "email_username", "email_secret", "email_secret_key"):
                name = "monitoring_" + field
                setattr(args, name, ask(tr, "ops.monitoring." + field, getattr(args, name)))
            try:
                args.monitoring_smtp_port = int(ask(tr, "ops.monitoring.smtp_port", args.monitoring_smtp_port))
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            args.monitoring_severity = select(tr, tuple((item, "ops.monitoring.severity." + item)
                for item in ("critical", "warning", "info")), "ops.monitoring.severity")
            if not args.monitoring_severity:
                return False
            args.monitoring_notification_language = select(tr, tuple(
                (item, "ops.monitoring.notification_language." + item.casefold())
                for item in ("zh_CN", "zh_TW", "en")),
                "ops.monitoring.notification_language")
            if not args.monitoring_notification_language:
                return False
        elif args.operation == "monitoring-robot":
            for field in ("namespace", "release", "alertmanager_name", "alertmanager_version", "relay_image",
                          "relay_auth_secret", "relay_auth_key", "robot_receiver", "robot_secret",
                          "robot_endpoint_key", "robot_signing_key"):
                name = "monitoring_" + field
                setattr(args, name, ask(tr, "ops.monitoring." + field, getattr(args, name)))
            args.monitoring_robot_kind = select(tr, tuple(
                (kind, "ops.monitoring.robot_kind_" + kind) for kind in ("wecom", "dingtalk", "feishu")),
                "ops.monitoring.robot_kind")
            if not args.monitoring_robot_kind:
                return False
            args.monitoring_notification_language = select(tr, tuple(
                (item, "ops.monitoring.notification_language." + item.casefold())
                for item in ("zh_CN", "zh_TW", "en")),
                "ops.monitoring.notification_language")
            if not args.monitoring_notification_language:
                return False
            args.monitoring_severity = select(tr, tuple((item, "ops.monitoring.severity." + item)
                for item in ("critical", "warning", "info")), "ops.monitoring.severity")
            if not args.monitoring_severity:
                return False
            args.monitoring_loki_endpoint = ask(tr, "ops.monitoring.loki_endpoint", args.monitoring_loki_endpoint or "")
            if args.monitoring_loki_endpoint:
                for field, default in (("monitoring_log_before_seconds", 300),
                                       ("monitoring_log_after_seconds", 60),
                                       ("monitoring_log_max_lines", 20),
                                       ("monitoring_log_max_message_bytes", 8192)):
                    raw = ask(tr, "ops.monitoring." + field.removeprefix("monitoring_"),
                              getattr(args, field, default))
                    try:
                        setattr(args, field, int(raw))
                    except (TypeError, ValueError):
                        print(tr("ops.error.choice"))
                        return False
                args.monitoring_grafana_explore_url = ask(
                    tr, "ops.monitoring.grafana_explore_url", args.monitoring_grafana_explore_url or "")
                if args.monitoring_grafana_explore_url:
                    args.monitoring_loki_datasource_uid = ask(
                        tr, "ops.monitoring.loki_datasource_uid", args.monitoring_loki_datasource_uid or "")
                    raw_org_id = ask(tr, "ops.monitoring.grafana_org_id", args.monitoring_grafana_org_id)
                    try:
                        args.monitoring_grafana_org_id = int(raw_org_id)
                    except (TypeError, ValueError):
                        print(tr("ops.error.choice"))
                        return False
        elif args.operation == "monitoring-protection-metrics":
            args.monitoring_namespace = ask(tr, "ops.monitoring.namespace", args.monitoring_namespace)
            args.monitoring_prometheus_name = ask(
                tr, "ops.monitoring.prometheus_name", args.monitoring_prometheus_name)
            args.monitoring_protection_target = ask(
                tr, "ops.monitoring.protection_target", args.monitoring_protection_target)
            args.monitoring_protection_token_file = ask(
                tr, "ops.monitoring.protection_token_file", args.monitoring_protection_token_file)
            return bool(args.monitoring_prometheus_name and args.monitoring_protection_target
                        and args.monitoring_protection_token_file)
        elif args.operation == "monitoring-systemd-collection":
            return True
        elif args.operation == "monitoring-systemd-remove":
            args.node = ask(tr, "ops.cli.node", args.node)
            return bool(args.node)
        elif args.operation in MONITORING_RULE_CAPABILITIES or args.operation in ("monitoring-longhorn-collection", "monitoring-lb-collection", "monitoring-lb", "monitoring-cilium-collection", "monitoring-network-probes"):
            args.monitoring_namespace = ask(tr, "ops.monitoring.namespace", args.monitoring_namespace)
            args.monitoring_prometheus_name = ask(tr, "ops.monitoring.prometheus_name", args.monitoring_prometheus_name)
            args.monitoring_release = ask(tr, "ops.monitoring.release", args.monitoring_release)
            if args.operation == "monitoring-longhorn-collection":
                args.monitoring_longhorn_namespace = ask(tr, "ops.monitoring.longhorn_namespace", args.monitoring_longhorn_namespace)
                return True
            if args.operation == "monitoring-lb-collection":
                return True
            if args.operation == "monitoring-cilium-collection":
                try:
                    args.monitoring_hold_seconds = int(ask(
                        tr, "ops.monitoring.hold_seconds", args.monitoring_hold_seconds))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
                return True
            if args.operation == "monitoring-network-probes":
                targets = []
                while len(targets) < 32:
                    value = ask(tr, "ops.monitoring.network_target", None)
                    if not value:
                        break
                    targets.append(value)
                args.monitoring_network_target = targets
                return bool(targets)
            if args.operation in ("monitoring-scrape-rules", "monitoring-etcd-rules", "monitoring-control-plane-rules", "monitoring-dns-rules"):
                args.monitoring_target = ask(tr, "ops.monitoring.targets", "").split()
            if args.operation == monitoring_node_network.NAME:
                args.monitoring_network_ruleset = ask(tr, "ops.monitoring.node_network_ruleset",
                                                      args.monitoring_network_ruleset)
                targets = ask(tr, "ops.monitoring.node_network_targets", "")
                if not targets:
                    return False
                args.monitoring_target = targets.split()
                try:
                    for _, option, _ in monitoring_node_network.OPTIONS:
                        field = "monitoring_" + option
                        setattr(args, field, int(ask(tr, "ops.monitoring." + option, getattr(args, field))))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
                if args.monitoring_hold_seconds is None:
                    args.monitoring_hold_seconds = monitoring_node_network.DEFAULT_HOLD
            if args.operation == "monitoring-dns-rules":
                try:
                    args.monitoring_dns_error_percent = int(ask(tr, "ops.monitoring.dns_error_percent", args.monitoring_dns_error_percent))
                    args.monitoring_dns_window_seconds = int(ask(tr, "ops.monitoring.dns_window_seconds", args.monitoring_dns_window_seconds))
                    args.monitoring_dns_latency_ms = int(ask(tr, "ops.monitoring.dns_latency_ms", args.monitoring_dns_latency_ms))
                    args.monitoring_dns_min_requests = int(ask(
                        tr, "ops.monitoring.dns_min_requests", args.monitoring_dns_min_requests))
                    args.monitoring_dns_deployment = ask(tr, "ops.monitoring.dns_deployment", args.monitoring_dns_deployment)
                    args.monitoring_dns_min_replicas = int(ask(tr, "ops.monitoring.dns_min_replicas", args.monitoring_dns_min_replicas))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
            if args.operation == "monitoring-certificate-rules":
                args.monitoring_certificate = ask(tr, "ops.monitoring.certificates", "").split()
                try:
                    args.monitoring_certificate_expiry_days = int(ask(
                        tr, "ops.monitoring.certificate_expiry_days", args.monitoring_certificate_expiry_days))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
            if args.operation in ("monitoring-lb-rules", "monitoring-lb"):
                try:
                    args.monitoring_lb_capacity_percent = int(ask(
                        tr, "ops.monitoring.lb_capacity_percent", args.monitoring_lb_capacity_percent
                    ))
                    args.monitoring_lb_connection_error_threshold = int(ask(
                        tr, "ops.monitoring.lb_connection_error_threshold",
                        args.monitoring_lb_connection_error_threshold
                    ))
                    args.monitoring_lb_drift_threshold = int(ask(
                        tr, "ops.monitoring.lb_drift_threshold", args.monitoring_lb_drift_threshold
                    ))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
            if args.operation == "monitoring-longhorn-disk-rules":
                try:
                    args.monitoring_longhorn_disk_used_percent = int(ask(
                        tr, "ops.monitoring.longhorn_disk_used_percent", args.monitoring_longhorn_disk_used_percent
                    ))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
            if args.operation == "monitoring-workload-health-rules":
                try:
                    args.monitoring_restart_threshold = int(ask(
                        tr, "ops.monitoring.restart_threshold", args.monitoring_restart_threshold
                    ))
                    args.monitoring_restart_window_seconds = int(ask(
                        tr, "ops.monitoring.restart_window_seconds", args.monitoring_restart_window_seconds
                    ))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
            if args.operation == "monitoring-workload-rules":
                args.monitoring_deployment = ask(tr, "ops.monitoring.deployments", "").split()
            if args.operation in ("monitoring-statefulset-rules", "monitoring-daemonset-rules"):
                args.monitoring_controller = ask(tr, "ops.monitoring.controllers", "").split()
            if args.operation in ("monitoring-storage-rules", "monitoring-longhorn-rules"):
                args.monitoring_pvc = ask(tr, "ops.monitoring.pvcs", "").split()
            if args.operation == "monitoring-storage-rules":
                try:
                    args.monitoring_free_percent = int(ask(tr, "ops.monitoring.free_percent", args.monitoring_free_percent))
                except (TypeError, ValueError):
                    print(tr("ops.error.choice"))
                    return False
            hold = ask(tr, "ops.monitoring.hold_seconds", args.monitoring_hold_seconds)
            age = ask(tr, "ops.monitoring.max_age", args.monitoring_max_age)
            try:
                args.monitoring_hold_seconds = int(hold)
                args.monitoring_max_age = int(age)
            except (TypeError, ValueError):
                print(tr("ops.error.choice"))
                return False
            args.monitoring_severity = select(
                tr, tuple((item, "ops.monitoring.severity." + item)
                          for item in ("critical", "warning", "info")), "ops.monitoring.severity")
            if not args.monitoring_severity:
                return False
        elif args.operation == "node-join":
            for field in ("node", "node_address", "node_interface", "data_device"):
                setattr(args, field, ask(tr, "ops.cli." + field, getattr(args, field)))
        elif args.operation in ("node-retire", "node-replace"):
            args.node = ask(tr, "ops.cli.node", args.node)
            if args.operation == "node-replace":
                for field in ("replacement_name", "node_address", "node_interface", "data_device"):
                    setattr(args, field, ask(tr, "ops.cli." + field, getattr(args, field)))
        if args.operation in ("node-maintenance", "node-retire", "node-replace", "cluster-upgrade"):
            answer = select(
                tr,
                ((False, "ops.choice.keep"), (True, "ops.choice.allow")),
                "ops.cli.delete_emptydir",
            )
            args.delete_emptydir = answer is True
    elif action in ("change-apply", "change-continue"):
        args.plan_file = ask(tr, "ops.cli.plan_file", args.plan_file)
    elif action == "change-status":
        args.plan_id = ask(tr, "ops.cli.plan_id", args.plan_id)
    elif action == "lock-recover":
        print(tr("ops.lock.recovery_guide"))
        args.lock_owner = ask(tr, "ops.cli.lock_owner", args.lock_owner)
        args.resource_version = ask(tr, "ops.cli.resource_version", args.resource_version)
        args.confirm = ask(tr, "ops.cli.confirm")
    elif action in ("backup-plan", "backup-create"):
        args.scope = select(
            tr,
            tuple(
                (name, "ops.scope." + name.replace("-", "_"))
                for name in ("configuration", "control-plane")
            ),
            "ops.cli.scope",
        )
        if not args.scope:
            return False
        if action == "backup-create":
            args.recipient = ask(tr, "ops.cli.recipient", args.recipient)
    elif action in ("backup-verify", "restore-plan", "restore-execute", "restore-rehearse"):
        args.backup = ask(tr, "ops.cli.backup", args.backup)
        args.identity = ask(tr, "ops.cli.identity", args.identity)
        if action != "backup-verify":
            args.restore_target = ask(tr, "ops.cli.restore_target", args.restore_target)
        if action in ("restore-execute", "restore-rehearse"):
            args.source_fingerprint = ask(tr, "ops.cli.source_fingerprint", args.source_fingerprint)
            args.confirm = ask(tr, "ops.cli.confirm")
    elif action in ("report", "security-check"):
        args.target = ask(tr, "ops.cli.target", args.target)
        if args.target:
            args.sudo = True
            args.ssh_config = ask(tr, "ops.cli.ssh_config", args.ssh_config)
    return True


def menu(args, tr, execute):
    defaults = vars(args).copy()
    while True:
        group = select(
            tr, tuple((name, "ops.menu." + name) for name, _ in GROUPS), "ops.menu.title"
        )
        if group is None:
            return 0
        if group is False:
            continue
        actions = next(items for name, items in GROUPS if name == group)
        action = select(
            tr,
            tuple((name, "ops.cli." + name.replace("-", "_")) for name in actions),
            "ops.menu." + group,
        )
        if not action:
            continue
        current = argparse.Namespace(**defaults)
        current.action = action
        if configure(current, tr):
            execute(current, tr)
            # Remember connection preferences, never destructive confirmations.
            for field in (
                "control_target",
                "kubeconfig",
                "ssh_config",
                "ssh_identity",
                "config",
                "profile_name",
            ):
                defaults[field] = getattr(current, field)
