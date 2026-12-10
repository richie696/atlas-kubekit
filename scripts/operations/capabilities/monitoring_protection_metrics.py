# SPDX-License-Identifier: MIT
"""Plan and publish the protected M1 exporter scrape path."""
from pathlib import Path

from ..models import OperationError
from ..monitoring import protection_metrics_scrape
from ..protection.metrics_systemd import read_private_token


REQUIRES_CONFIGURATION = False


def parameters(value):
    required = {"namespace", "prometheusName", "target", "tokenFile", "expected"}
    if not isinstance(value, dict) or set(value) != required:
        raise OperationError("ops.change.invalid_parameters")
    namespace = protection_metrics_scrape.resource_name(value["namespace"])
    prometheus_name = protection_metrics_scrape.resource_name(value["prometheusName"])
    target = protection_metrics_scrape._private_target(value["target"])
    token_file = value["tokenFile"]
    if (not isinstance(token_file, str) or not Path(token_file).is_absolute()
            or any(ord(char) < 32 for char in token_file) or len(token_file) > 2048):
        raise OperationError("ops.change.invalid_parameters")
    expected = value["expected"]
    if (not isinstance(expected, dict) or set(expected) != {"prometheus", "secret", "scrapeConfig"}
            or not isinstance(expected["prometheus"], dict)
            or set(expected["prometheus"]) != {"uid", "specHash"}
            or not all(isinstance(part, str) and part for part in expected["prometheus"].values())):
        raise OperationError("ops.change.invalid_parameters")
    for field in ("secret", "scrapeConfig"):
        row = expected[field]
        expected_keys = {"uid", "resourceVersion"} if field == "secret" else {"uid", "specHash"}
        if row is not None and (not isinstance(row, dict) or set(row) != expected_keys):
            raise OperationError("ops.change.invalid_parameters")
        if row is not None and not all(isinstance(part, str) and part for part in row.values()):
            raise OperationError("ops.change.invalid_parameters")
    return {"namespace": namespace, "prometheusName": prometheus_name, "target": target,
            "tokenFile": token_file, "expected": expected}


def from_arguments(args, configuration, environment):
    if not args.monitoring_protection_target or not args.monitoring_protection_token_file:
        raise OperationError("ops.change.invalid_parameters")
    namespace = args.monitoring_namespace
    prometheus_name = args.monitoring_prometheus_name
    target = args.monitoring_protection_target
    token_file = str(Path(args.monitoring_protection_token_file).absolute())
    expected = protection_metrics_scrape.capture(
        environment.client, namespace, prometheus_name, target)
    return parameters({"namespace": namespace, "prometheusName": prometheus_name,
                       "target": target, "tokenFile": token_file, "expected": expected})


def preview(value):
    values = parameters(value)
    return (("ops.monitoring.protection_metrics_preview",
             (values["target"], values["prometheusName"], values["namespace"])),
            ("ops.monitoring.protection_metrics_warning", ()))


def observe(value, environment):
    values = parameters(value)
    current = protection_metrics_scrape.capture(
        environment.client, values["namespace"], values["prometheusName"], values["target"])
    if current != values["expected"]:
        raise OperationError("ops.change.stale")
    return current


def apply(value, environment, checkpoint, run_id):
    values = parameters(value)
    try:
        token = read_private_token(values["tokenFile"])
    except ValueError:
        raise OperationError("ops.monitoring.protection_token_invalid") from None
    result = protection_metrics_scrape.publish(
        environment.client, values["namespace"], values["prometheusName"],
        values["target"], values["expected"], token, checkpoint)
    del token
    return result


def continue_parameters(value, environment):
    values = parameters(value)
    expected = protection_metrics_scrape.capture(
        environment.client, values["namespace"], values["prometheusName"], values["target"])
    return parameters({**values, "expected": expected})
