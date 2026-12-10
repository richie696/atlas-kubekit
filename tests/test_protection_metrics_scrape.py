# SPDX-License-Identifier: MIT
import os
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.monitoring import protection_metrics_scrape as scrape
from scripts.operations.protection.metrics_systemd import read_private_token


class FakeClient:
    def __init__(self, prometheus=None):
        self.prometheus = prometheus or {
            "metadata": {"uid": "prom-uid", "resourceVersion": "11"},
            "spec": {"scrapeConfigSelector": {"matchLabels": {"release": "kube-prometheus-stack"}},
                     "scrapeConfigNamespaceSelector": None},
        }
        self.secret = None
        self.scrape_config = None
        self.writes = []

    def get(self, kind, name=None, namespace=None, optional=False):
        if kind == scrape.publication.PROMETHEUS:
            return self.prometheus
        if kind == "scrapeconfigs.monitoring.coreos.com":
            return self.scrape_config
        raise AssertionError(kind)

    def managed_secret_identity(self, namespace, name, key):
        if self.secret is None:
            return None
        metadata = self.secret["metadata"]
        return {"uid": metadata["uid"], "resourceVersion": metadata["resourceVersion"],
                "owner": metadata["labels"].get(scrape.OWNER),
                "component": metadata["labels"].get(scrape.COMPONENT),
                "present": key in self.secret.get("stringData", {})}

    def create(self, resource):
        self.writes.append(resource)
        value = dict(resource)
        value["metadata"] = dict(resource["metadata"], uid="created-" + resource["kind"],
                                 resourceVersion="1")
        if resource["kind"] == "Secret":
            self.secret = value
        else:
            self.scrape_config = value
        return value

    def replace(self, resource):
        self.writes.append(resource)
        value = dict(resource)
        old = self.secret if resource["kind"] == "Secret" else self.scrape_config
        value["metadata"] = dict(old["metadata"], **resource["metadata"], resourceVersion="2")
        if resource["kind"] == "Secret":
            self.secret = value
        else:
            self.scrape_config = value
        return value


class ProtectionMetricsScrapeTests(unittest.TestCase):
    def test_manifest_uses_selected_labels_and_secret_reference(self):
        client = FakeClient()
        _, _, manifest = scrape._manifest_with_operator_labels(
            client, "monitoring", "prometheus", "10.20.1.20")
        self.assertEqual("kube-prometheus-stack", manifest["metadata"]["labels"]["release"])
        self.assertEqual("monitoring.coreos.com/v1alpha1", manifest["apiVersion"])
        self.assertEqual("10.20.1.20:9811", manifest["spec"]["staticConfigs"][0]["targets"][0])
        self.assertEqual({"type": "Bearer", "credentials": {
            "name": scrape.SECRET, "key": scrape.SECRET_KEY}}, manifest["spec"]["authorization"])
        self.assertNotIn("a" * 48, str(manifest))

    def test_manifest_refuses_public_or_invalid_target(self):
        labels = {scrape.OWNER: "monitoring", scrape.COMPONENT: scrape.SCRAPE_COMPONENT}
        for target in ("8.8.8.8", "127.0.0.1", "169.254.1.2", "::1", "localhost"):
            with self.subTest(target=target), self.assertRaises(OperationError):
                scrape.scrape_manifest("monitoring", target, labels)

    def test_manifest_refuses_unselected_or_unsupported_scrape_config(self):
        cases = (
            {"scrapeConfigSelector": None},
            {"scrapeConfigSelector": {"matchExpressions": [{"key": "release"}]}},
            {"scrapeConfigSelector": {}, "scrapeConfigNamespaceSelector": {"matchLabels": {"env": "prod"}}},
            {"scrapeConfigSelector": {}, "scrapeConfigNamespaceSelector": {}},
        )
        for spec in cases:
            with self.subTest(spec=spec), self.assertRaises(OperationError):
                scrape._manifest_with_operator_labels(
                    FakeClient({"metadata": {"uid": "p", "resourceVersion": "1"}, "spec": spec}),
                    "monitoring", "prometheus", "10.20.1.20")

    def test_publish_creates_dedicated_secret_and_scrapeconfig(self):
        client = FakeClient()
        expected = scrape.capture(client, "monitoring", "prometheus", "10.20.1.20")
        token = "a" * 48
        checkpoints = []
        result = scrape.publish(client, "monitoring", "prometheus", "10.20.1.20",
                                expected, token, checkpoints.append)
        self.assertEqual(["protection-metrics-secret", "protection-metrics-scrape-config"], checkpoints)
        self.assertEqual("resources-written", result["state"])
        self.assertEqual(token, client.secret["stringData"]["token"])
        self.assertEqual("monitoring", client.secret["metadata"]["labels"][scrape.OWNER])
        self.assertEqual(scrape.SCRAPE_CONFIG, client.scrape_config["metadata"]["name"])
        self.assertEqual("unverified", result["scraping"])

    def test_publish_rejects_foreign_secret(self):
        client = FakeClient()
        client.secret = {"metadata": {"uid": "foreign", "resourceVersion": "1",
                                      "labels": {scrape.OWNER: "somebody-else",
                                                  scrape.COMPONENT: scrape.SECRET_COMPONENT}},
                         "stringData": {"token": "secret"}}
        with self.assertRaises(OperationError):
            scrape.capture(client, "monitoring", "prometheus", "10.20.1.20")
        self.assertEqual([], client.writes)

    def test_private_token_reader_requires_owner_only_regular_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            path.write_text("a" * 48, encoding="ascii")
            path.chmod(0o600)
            self.assertEqual("a" * 48, read_private_token(path))
            path.chmod(0o640)
            with self.assertRaises(ValueError):
                read_private_token(path)
            path.unlink()
            os.symlink("/dev/null", path)
            with self.assertRaises(ValueError):
                read_private_token(path)


if __name__ == "__main__":
    unittest.main()
