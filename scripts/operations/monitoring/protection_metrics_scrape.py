# SPDX-License-Identifier: MIT
"""Publish the protected host-side backup exporter into Prometheus Operator."""
import copy
import ipaddress
import re

from ..adapters.kubernetes import resource_name
from ..models import OperationError, fingerprint
from . import publication


SECRET = "atlas-kubekit-protection-metrics-auth"
SCRAPE_CONFIG = "atlas-kubekit-protection-metrics"
SECRET_COMPONENT = "backup-protection-metrics-auth"
SCRAPE_COMPONENT = "backup-protection-metrics-scrape"
OWNER = "atlas-kubekit.io/managed-by"
COMPONENT = "atlas-kubekit.io/component"
SPEC_HASH = publication.SPEC_HASH
SECRET_KEY = "token"
_RFC1918 = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"))


def _private_target(value):
    if not isinstance(value, str):
        raise OperationError("ops.change.invalid_parameters")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise OperationError("ops.change.invalid_parameters") from None
    if address.version != 4 or not any(address in network for network in _RFC1918):
        raise OperationError("ops.change.invalid_parameters")
    return str(address)


def _labels(prometheus):
    spec = prometheus.get("spec")
    if not isinstance(spec, dict):
        raise OperationError("ops.monitoring.selector")
    selector = spec.get("scrapeConfigSelector")
    namespace_selector = spec.get("scrapeConfigNamespaceSelector")
    if (not isinstance(selector, dict) or namespace_selector is not None
            or set(selector) - {"matchLabels", "matchExpressions"}
            or selector.get("matchExpressions")):
        raise OperationError("ops.monitoring.selector")
    match = selector.get("matchLabels", {})
    if not isinstance(match, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in match.items()):
        raise OperationError("ops.monitoring.selector")
    result = dict(match)
    for key, value in ((OWNER, "monitoring"), (COMPONENT, SCRAPE_COMPONENT)):
        if key in result and result[key] != value:
            raise OperationError("ops.monitoring.selector")
        result[key] = value
    return result


def scrape_manifest(namespace, target, labels):
    namespace = resource_name(namespace)
    target = _private_target(target)
    if (not isinstance(labels, dict) or not labels
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for key, value in labels.items())):
        raise OperationError("ops.change.invalid_parameters")
    return {
        "apiVersion": "monitoring.coreos.com/v1alpha1",
        "kind": "ScrapeConfig",
        "metadata": {"name": SCRAPE_CONFIG, "namespace": namespace,
                     "labels": dict(labels)},
        "spec": {
            "staticConfigs": [{"targets": [target + ":9811"],
                               "labels": {"job": "atlas-kubekit-protection-metrics",
                                          "atlas_kubekit_component": "backup_protection"}}],
            "metricsPath": "/metrics",
            "scrapeInterval": "30s",
            "authorization": {"type": "Bearer",
                              "credentials": {"name": SECRET, "key": SECRET_KEY}},
        },
    }


def _secret_identity(client, namespace):
    return client.managed_secret_identity(namespace, SECRET, SECRET_KEY)


def _resource_identity(value, expected_component):
    if value is None:
        return None
    try:
        metadata = value["metadata"]
        labels = metadata["labels"]
        annotations = metadata.get("annotations", {})
        uid, resource_version = metadata["uid"], metadata["resourceVersion"]
        spec = value["spec"]
        if (labels.get(OWNER) != "monitoring" or labels.get(COMPONENT) != expected_component
                or annotations.get(SPEC_HASH) != fingerprint(spec)
                or not isinstance(uid, str) or not uid
                or not isinstance(resource_version, str) or not resource_version):
            raise ValueError()
        return {"uid": uid, "specHash": fingerprint(spec)}
    except (KeyError, AttributeError, TypeError, ValueError):
        raise OperationError("ops.change.foreign_resource") from None


def _manifest_with_operator_labels(client, namespace, prometheus_name, target):
    prometheus = client.get(publication.PROMETHEUS, prometheus_name, namespace)
    metadata = publication._metadata(prometheus)
    labels = _labels(prometheus)
    manifest = scrape_manifest(namespace, target, labels)
    return prometheus, metadata, manifest


def capture(client, namespace, prometheus_name, target):
    namespace = resource_name(namespace)
    prometheus_name = resource_name(prometheus_name)
    target = _private_target(target)
    prometheus, metadata, manifest = _manifest_with_operator_labels(
        client, namespace, prometheus_name, target)
    secret = _secret_identity(client, namespace)
    if secret is not None:
        if (secret.get("owner") != "monitoring" or secret.get("component") != SECRET_COMPONENT
                or not secret.get("present")):
            raise OperationError("ops.change.foreign_resource")
        secret_state = {key: secret[key] for key in ("uid", "resourceVersion")}
    else:
        secret_state = None
    current = client.get("scrapeconfigs.monitoring.coreos.com", SCRAPE_CONFIG,
                         namespace, optional=True)
    labels = current.get("metadata", {}).get("labels", {}) if current else {}
    if current is not None and any(labels.get(key) != value
                                   for key, value in manifest["metadata"]["labels"].items()):
        raise OperationError("ops.change.foreign_resource")
    return {
        "prometheus": {"uid": metadata["uid"], "specHash": fingerprint(prometheus["spec"])},
        "secret": secret_state,
        "scrapeConfig": _resource_identity(current, SCRAPE_COMPONENT),
    }


def publish(client, namespace, prometheus_name, target, expected, token, checkpoint):
    """Publish one owner-scoped Secret and ScrapeConfig with API resourceVersion CAS."""
    before = capture(client, namespace, prometheus_name, target)
    if before != expected:
        raise OperationError("ops.change.stale")
    _, _, manifest = _manifest_with_operator_labels(client, namespace, prometheus_name, target)

    secret_state = _secret_identity(client, namespace)
    if secret_state is None:
        secret = {"apiVersion": "v1", "kind": "Secret",
                  "metadata": {"name": SECRET, "namespace": namespace,
                               "labels": {OWNER: "monitoring", COMPONENT: SECRET_COMPONENT}},
                  "type": "Opaque", "stringData": {SECRET_KEY: token}}
        result = client.create(secret)
        if result is None:
            raise OperationError("ops.change.stale")
    else:
        if (secret_state.get("owner") != "monitoring"
                or secret_state.get("component") != SECRET_COMPONENT
                or not secret_state.get("present")
                or {key: secret_state[key] for key in ("uid", "resourceVersion")}
                != expected["secret"]):
            raise OperationError("ops.change.stale")
        secret = {"apiVersion": "v1", "kind": "Secret",
                  "metadata": {"name": SECRET, "namespace": namespace,
                               "resourceVersion": secret_state["resourceVersion"],
                               "labels": {OWNER: "monitoring", COMPONENT: SECRET_COMPONENT}},
                  "type": "Opaque", "stringData": {SECRET_KEY: token}}
        result = client.replace(secret)
        if result is None:
            raise OperationError("ops.change.stale")
    written_secret = _secret_identity(client, namespace)
    if (written_secret is None or written_secret.get("owner") != "monitoring"
            or written_secret.get("component") != SECRET_COMPONENT
            or not written_secret.get("present")):
        raise OperationError("ops.change.stale")
    checkpoint("protection-metrics-secret")

    current = client.get("scrapeconfigs.monitoring.coreos.com", SCRAPE_CONFIG,
                         namespace, optional=True)
    if _resource_identity(current, SCRAPE_COMPONENT) != expected["scrapeConfig"]:
        raise OperationError("ops.change.stale")
    value = copy.deepcopy(manifest if current is None else current)
    value.setdefault("metadata", {}).setdefault("labels", {}).update(manifest["metadata"]["labels"])
    value.setdefault("metadata", {}).setdefault("annotations", {})[SPEC_HASH] = fingerprint(manifest["spec"])
    value["spec"] = manifest["spec"]
    result = client.create(value) if current is None else client.replace(value)
    if result is None:
        raise OperationError("ops.change.stale")
    checkpoint("protection-metrics-scrape-config")
    return {"state": "resources-written", "secret": "present",
            "scrapeConfig": SCRAPE_CONFIG, "scraping": "unverified"}
