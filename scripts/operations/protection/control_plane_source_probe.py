# SPDX-License-Identifier: MIT
"""Read-only proof that a registered single-CP source is fenced before C2."""
from dataclasses import dataclass
import ipaddress
import json
import socket
from typing import Optional

from ..adapters.pinned_ssh import PinnedSSH
from ..models import OperationError
from .recovery_point import read_manifest


_FACTS_SCHEMA = "control-plane-source-facts/v1beta1"


@dataclass(frozen=True)
class ControlPlaneSourceIsolationReport:
    source_target_id: str
    cluster_identity: str
    api_vip: str
    hostname: str
    host_key_fingerprint: str
    checks: tuple[str, ...]
    evidence_id: Optional[str] = None
    asset_id: Optional[str] = None
    expires_at: Optional[str] = None


def _remote_probe_script(source_host):
    return ("set -euo pipefail\n"
            "python3 - <<'ATLAS_CP_SOURCE_FACTS_PY'\n"
            "import json, platform, socket, subprocess\n"
            "properties = subprocess.check_output(\n"
            "    ['systemctl','show','--property=LoadState,ActiveState','kubelet.service'],\n"
            "    text=True).splitlines()\n"
            "kubelet_unit = dict(line.split('=', 1) for line in properties if line)\n"
            "kubelet_state = kubelet_unit.get('ActiveState')\n"
            "if kubelet_unit.get('LoadState') != 'loaded' or kubelet_state not in ('active', 'inactive'):\n"
            "    raise RuntimeError()\n"
            "kubelet = kubelet_state == 'active'\n"
            "local_api = False\n"
            f"for address in ('127.0.0.1', {source_host!r}):\n"
            "    api = socket.socket(); api.settimeout(1.5)\n"
            "    try:\n"
            "        api.connect((address, 6443)); local_api = True\n"
            "    except ConnectionRefusedError:\n"
            "        pass\n"
            "    finally:\n"
            "        api.close()\n"
            "print(json.dumps({'schemaVersion': " + repr(_FACTS_SCHEMA) + ", "
            "'hostname': platform.node().split('.')[0], 'kubeletActive': kubelet, "
            "'localApiServing': local_api}, sort_keys=True))\n"
            "ATLAS_CP_SOURCE_FACTS_PY\n")


def _source_facts(ssh, source):
    try:
        raw = ssh.run_script(source, _remote_probe_script(source.host).encode("utf-8"), timeout=30)
        facts = json.loads(raw.decode("utf-8"))
    except OperationError:
        raise
    except (AttributeError, UnicodeError, ValueError, TypeError):
        raise OperationError("ops.protection.control_plane_source_isolation") from None
    if (not isinstance(facts, dict)
            or set(facts) != {"schemaVersion", "hostname", "kubeletActive", "localApiServing"}
            or facts["schemaVersion"] != _FACTS_SCHEMA
            or not isinstance(facts["hostname"], str) or not facts["hostname"]
            or type(facts["kubeletActive"]) is not bool
            or type(facts["localApiServing"]) is not bool):
        raise OperationError("ops.protection.control_plane_source_isolation")
    return facts


def _api_vip_addresses(api_vip):
    try:
        addresses = {row[4][0] for row in socket.getaddrinfo(
            api_vip, 6443, family=socket.AF_INET, type=socket.SOCK_STREAM,
        )}
        if not addresses:
            raise OSError()
        return tuple(sorted({str(ipaddress.IPv4Address(value)) for value in addresses}))
    except (OSError, ipaddress.AddressValueError):
        raise OperationError("ops.error.target") from None


def _api_is_refused(address, *, timeout=2):
    try:
        with socket.create_connection((address, 6443), timeout=timeout):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        # Timeout, routing failure and all unknown network states are not proof
        # that the source API is fenced.
        raise OperationError("ops.error.target") from None


class ControlPlaneSourceIsolationProbe:
    """Require a pinned reachable source CP with stopped kubelet and refused APIs."""

    def __init__(self, *, ssh=None, facts_provider=None,
                 api_probe=_api_is_refused, vip_resolver=_api_vip_addresses):
        if ssh is not None and facts_provider is not None:
            raise ValueError("provide either ssh or facts_provider")
        self.ssh = ssh or PinnedSSH()
        self.facts_provider = facts_provider or (lambda source: _source_facts(self.ssh, source))
        self.api_probe = api_probe
        self.vip_resolver = vip_resolver

    def inspect(self, manifest, source):
        point = read_manifest(manifest)
        if (point["objectKind"] != "control-plane"
                or point["clusterIdentity"] != source.cluster_identity):
            raise OperationError("ops.protection.control_plane_source_isolation")
        return self.inspect_registered_source(source)

    def inspect_registered_source(self, source):
        facts = self.facts_provider(source)
        if (not isinstance(facts, dict)
                or type(facts.get("kubeletActive")) is not bool
                or type(facts.get("localApiServing")) is not bool
                or not isinstance(facts.get("hostname"), str)
                or not facts["hostname"]
                or facts["kubeletActive"] is not False
                or facts["localApiServing"] is not False):
            raise OperationError("ops.protection.control_plane_source_isolation")
        addresses = self.vip_resolver(source.api_vip)
        if not isinstance(addresses, (tuple, list)) or not addresses:
            raise OperationError("ops.protection.control_plane_source_isolation")
        try:
            normalized = tuple(sorted({str(ipaddress.IPv4Address(value)) for value in addresses}))
        except (ipaddress.AddressValueError, TypeError):
            raise OperationError("ops.protection.control_plane_source_isolation") from None
        if not all(self.api_probe(address) is True for address in normalized):
            raise OperationError("ops.protection.control_plane_source_isolation")
        return ControlPlaneSourceIsolationReport(
            source_target_id=source.source_target_id,
            cluster_identity=source.cluster_identity,
            api_vip=source.api_vip,
            hostname=facts["hostname"],
            host_key_fingerprint=source.host_key_fingerprint,
            checks=("registered-source-host-key", "source-kubelet-stopped",
                    "source-local-api-refused", "source-api-vip-refused"),
        )


class ControlPlaneSourceIsolationGate:
    """Resolve a trusted source registration for the manifest before target writes."""

    def __init__(self, sources, probe=None):
        self.sources = sources
        self.probe = probe or ControlPlaneSourceIsolationProbe()

    def verify(self, manifest):
        point = read_manifest(manifest)
        if point["objectKind"] != "control-plane":
            raise OperationError("ops.protection.invalid")
        source = self.sources.resolve(point["clusterIdentity"])
        if source.cluster_identity != point["clusterIdentity"]:
            raise OperationError("ops.protection.control_plane_source_isolation")
        return self.probe.inspect(point, source)
