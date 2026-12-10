# SPDX-License-Identifier: MIT
"""Render and inspect both monitoring topologies against a pinned Helm chart.

Usage: python3 tests/e2e/monitoring_topology_render.py --chart /path/to/kube-prometheus-stack.tgz
"""
import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.addons.monitoring_topology import (
    agent_values,
    center_values,
    verify_rendered_mode,
)
from scripts.addons.logging_values import render as logging_values
from scripts.addons.sources import manifest_loader, yaml_module


def render(chart, release, mode, values, namespace="monitoring"):
    yaml = yaml_module()
    with tempfile.TemporaryDirectory(prefix="atlas-monitoring-topology-") as temp:
        values_path = Path(temp) / f"{mode}.yaml"
        values_path.write_text(yaml.safe_dump(values, sort_keys=False), encoding="utf-8")
        result = subprocess.run(
            ["helm", "template", release, str(chart), "--namespace", namespace,
             "--include-crds", "-f", str(values_path)],
            check=True, capture_output=True, text=True,
        )
    return result.stdout


def resources(manifest):
    yaml = yaml_module()
    return [item for item in yaml.load_all(manifest, Loader=manifest_loader(yaml))
            if isinstance(item, dict)]


def assert_rendered_alloy_ca(chart):
    _, values = logging_values(remote_loki_url="https://ingest.example.invalid/loki/api/v1/push",
                              remote_token_secret="atlas-loki-token", remote_ca_secret="atlas-loki-ca",
                              cluster_id="render-probe")
    objects = resources(render(chart, "alloy", "agent", yaml_module().safe_load(values), "logging"))
    workload, = (item for item in objects if item.get("kind") == "Deployment")
    pod = workload["spec"]["template"]["spec"]
    volume, = (item for item in pod["volumes"] if item["name"] == "atlas-loki-ca")
    container, = (item for item in pod["containers"] if item["name"] == "alloy")
    mount, = (item for item in container["volumeMounts"] if item["name"] == "atlas-loki-ca")
    if volume["secret"] != {"secretName": "atlas-loki-ca", "items": [{"key": "ca.crt", "path": "ca.crt"}]}:
        raise AssertionError("rendered Alloy Pod lost its Loki CA Secret reference")
    if mount["mountPath"] != "/etc/atlas-loki-ca" or mount.get("readOnly") is not True:
        raise AssertionError("rendered Alloy container lost its read-only CA mount")
    print("Agent Alloy rendered and verified with the private CA mounted")


def assert_rendered_chart(chart):
    center_manifest = render(chart, "atlas-center", "center", center_values("en"))
    center_summary = verify_rendered_mode("center", center_manifest)
    center_resources = resources(center_manifest)
    center_prometheus = [item for item in center_resources if item.get("kind") == "Prometheus"]
    if (len(center_prometheus) != 1
            or center_prometheus[0].get("spec", {}).get("enableRemoteWriteReceiver") is not True):
        raise AssertionError("rendered center does not expose the Prometheus Remote Write receiver")
    if center_prometheus[0].get("spec", {}).get("scrapeConfigSelector") != {
            "matchLabels": {"atlas-kubekit.io/managed-by": "monitoring"}}:
        raise AssertionError("rendered center does not select Atlas-managed scrape configs")
    rendered_alerts = {rule.get("alert") for resource in center_resources
                       if resource.get("kind") == "PrometheusRule"
                       for group in resource.get("spec", {}).get("groups", [])
                       for rule in group.get("rules", []) if isinstance(rule, dict)}
    if "AtlasBackupNeverSucceeded" not in rendered_alerts:
        raise AssertionError("rendered center does not include backup protection alerts")

    token_secret = "atlas-center-write-token"
    ca_secret = "atlas-center-ca"
    endpoint = "https://metrics.example.invalid/api/v1/write"
    agent_manifest = render(
        chart,
        "atlas-spoke",
        "agent",
        agent_values("render-probe", endpoint, token_secret, ca_secret),
    )
    agent_summary = verify_rendered_mode("agent", agent_manifest)
    agent_resources = resources(agent_manifest)
    agents = [item for item in agent_resources if item.get("kind") == "PrometheusAgent"]
    if len(agents) != 1:
        raise AssertionError("rendered spoke must contain exactly one PrometheusAgent")
    spec = agents[0].get("spec", {})
    remote_write = spec.get("remoteWrite", [])
    if len(remote_write) != 1:
        raise AssertionError("rendered PrometheusAgent must contain exactly one Remote Write target")
    target = remote_write[0]
    if target.get("url") != endpoint or spec.get("externalLabels", {}).get("cluster") != "render-probe":
        raise AssertionError("rendered Remote Write target lost its URL or cluster identity")
    if target.get("authorization", {}).get("credentials") != {"name": token_secret, "key": "token"}:
        raise AssertionError("rendered Remote Write auth must use a Kubernetes Secret reference")
    tls_ca = target.get("tlsConfig", {}).get("ca", {}).get("secret")
    if tls_ca != {"name": ca_secret, "key": "ca.crt"}:
        raise AssertionError("rendered Remote Write TLS must retain its CA Secret reference")

    center_only = {"grafana", "alertmanager", "loki"}
    workloads = [item for item in agent_resources
                 if item.get("kind") in {"Deployment", "StatefulSet", "DaemonSet", "Service"}]
    leaked = []
    for item in workloads:
        metadata = item.get("metadata", {})
        labels = metadata.get("labels", {})
        names = [metadata.get("name", ""), *(
            value for key, value in labels.items()
            if key in {"app", "app.kubernetes.io/name", "app.kubernetes.io/component"}
        )]
        if any(component in str(name).casefold().split("-")
               for component in center_only for name in names):
            leaked.append(f"{item.get('kind')}/{metadata.get('name', '')}")
    if leaked:
        raise AssertionError("center-only workload rendered in spoke: " + ", ".join(leaked))
    if any(item.get("kind") in {"PrometheusRule", "Alertmanager", "AlertmanagerConfig"}
           for item in agent_resources):
        raise AssertionError("center rule/alert resources rendered in Agent mode")
    print(f"center topology rendered and verified: {center_summary}")
    print(f"Agent topology rendered and verified: {agent_summary}; no center-only resources")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chart", required=True, type=Path)
    parser.add_argument("--alloy-chart", type=Path)
    args = parser.parse_args()
    if not args.chart.is_file():
        parser.error(f"Chart archive does not exist: {args.chart}")
    assert_rendered_chart(args.chart.resolve())
    if args.alloy_chart:
        if not args.alloy_chart.is_file():
            parser.error(f"Alloy chart archive does not exist: {args.alloy_chart}")
        assert_rendered_alloy_ca(args.alloy_chart.resolve())


if __name__ == "__main__":
    main()
