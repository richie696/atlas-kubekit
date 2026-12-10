# SPDX-License-Identifier: MIT
"""Read-only facts for an explicitly registered control-plane restore target.

This probe is deliberately not a restore engine. It proves that the pinned SSH
target is an empty, supported host and that its API VIP is not already serving.
Source isolation and artifact/topology compatibility remain separate restore
gates and must be checked before any implementation performs remote writes.
"""
from dataclasses import dataclass
import http.client
import ipaddress
import json
import re
import socket
import ssl

from ..models import OperationError
from ..adapters.pinned_ssh import PinnedSSH
from .recovery_point import read_manifest


_FACTS_SCHEMA = "control-plane-restore-target-facts/v2"
_HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}[A-Za-z0-9]")


@dataclass(frozen=True)
class ControlPlaneTargetPreflightReport:
    restore_target_id: str
    hostname: str
    host: str
    api_vip: str
    api_port: int
    operating_system: str
    architecture: str
    kubeadm_version: str
    target_addresses: tuple[str, ...]
    resolved_api_vip_addresses: tuple[str, ...]
    checks: tuple[str, ...]


def _remote_probe_script(data_directory):
    """Return a fixed read-only probe; only the registry-derived path is embedded."""
    path_literal = repr(data_directory)
    return ("set -euo pipefail\n"
            "python3 - <<'ATLAS_CP_FACTS_PY'\n"
            "import ipaddress, json, os, platform, shutil, subprocess\n"
            "from pathlib import Path\n"
            f"restore_path = Path({path_literal})\n"
            "addresses = []\n"
            "raw = subprocess.run(['ip', '-j', '-4', 'addr', 'show'], check=True, "
            "capture_output=True, text=True).stdout\n"
            "for link in json.loads(raw):\n"
            "    for item in link.get('addr_info', []):\n"
            "        if item.get('family') == 'inet':\n"
            "            addresses.append(item['local'])\n"
            "release = {}\n"
            "for line in Path('/etc/os-release').read_text().splitlines():\n"
            "    if '=' in line:\n"
            "        key, value = line.split('=', 1)\n"
            "        release[key] = value.strip().strip('\\\"')\n"
            "state_paths = ['/etc/kubernetes/admin.conf', '/etc/kubernetes/pki', "
            "'/etc/kubernetes/manifests/kube-apiserver.yaml', "
            "'/etc/kubernetes/manifests/kube-controller-manager.yaml', "
            "'/etc/kubernetes/manifests/kube-scheduler.yaml', "
            "'/etc/kubernetes/manifests/etcd.yaml', '/var/lib/etcd/member', "
            "'/var/lib/kubelet/config.yaml', "
            "'/var/lib/kubelet/pki/kubelet-client-current.pem']\n"
            "state_present = any(Path(path).exists() or Path(path).is_symlink() "
            "for path in state_paths)\n"
            "path_chain = (restore_path, *restore_path.parents)\n"
            "if any(item.is_symlink() for item in path_chain):\n"
            "    restore_state = 'unsafe'\n"
            "elif not restore_path.exists():\n"
            "    restore_state = 'absent'\n"
            "elif not restore_path.is_dir():\n"
            "    restore_state = 'unsafe'\n"
            "else:\n"
            "    restore_stat = restore_path.lstat()\n"
            "    if restore_stat.st_uid != 0 or restore_stat.st_mode & 0o077:\n"
            "        restore_state = 'unsafe'\n"
            "    else:\n"
            "        restore_state = 'empty' if not any(restore_path.iterdir()) else 'non-empty'\n"
            "try:\n"
            "    active = subprocess.run(['systemctl', 'is-active', '--quiet', 'kubelet'], "
            "check=False).returncode == 0\n"
            "    kubelet_state = 'active' if active else 'inactive'\n"
            "except OSError:\n"
            "    kubelet_state = 'unknown'\n"
            "print(json.dumps({\n"
            f"    'schemaVersion': {_FACTS_SCHEMA!r},\n"
            "    'hostname': platform.node().split('.')[0],\n"
            "    'addresses': sorted(set(addresses)),\n"
            "    'osId': release.get('ID', '').lower(),\n"
            "    'osVersion': release.get('VERSION_ID', ''),\n"
            "    'architecture': platform.machine().lower(),\n"
            "    'clusterStatePresent': state_present,\n"
            "    'restoreDirectoryState': restore_state,\n"
            "    'kubeletState': kubelet_state,\n"
            "    'kubeadmVersion': (subprocess.run(['kubeadm', 'version', '-o', 'short'], "
            "check=False, capture_output=True, text=True, timeout=8).stdout.strip() "
            "if shutil.which('kubeadm') else None),\n"
            "    'containerdAvailable': shutil.which('containerd') is not None,\n"
            "}, sort_keys=True))\n"
            "ATLAS_CP_FACTS_PY\n").encode("utf-8")


def _validate_facts(facts):
    required = {"schemaVersion", "hostname", "addresses", "osId", "osVersion",
                "architecture", "clusterStatePresent", "restoreDirectoryState",
                "kubeletState", "kubeadmVersion", "containerdAvailable"}
    if not isinstance(facts, dict) or set(facts) != required or facts["schemaVersion"] != _FACTS_SCHEMA:
        raise OperationError("ops.protection.control_plane_target_preflight")
    if (not isinstance(facts["hostname"], str) or not _HOSTNAME.fullmatch(facts["hostname"])
            or not isinstance(facts["addresses"], list)
            or any(not isinstance(value, str) for value in facts["addresses"])
            or not isinstance(facts["osId"], str) or not isinstance(facts["osVersion"], str)
            or not isinstance(facts["architecture"], str)
            or type(facts["clusterStatePresent"]) is not bool
            or facts["restoreDirectoryState"] not in ("absent", "empty", "non-empty", "unsafe")
            or facts["kubeletState"] not in ("active", "inactive", "not-found", "unknown")
            or (facts["kubeadmVersion"] is not None
                and (not isinstance(facts["kubeadmVersion"], str)
                     or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+",
                                         facts["kubeadmVersion"])))
            or type(facts["containerdAvailable"]) is not bool):
        raise OperationError("ops.protection.control_plane_target_preflight")
    try:
        for address in facts["addresses"]:
            ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError:
        raise OperationError("ops.protection.control_plane_target_preflight") from None
    return facts


def _read_facts(ssh, target):
    try:
        raw = ssh.run_script(target, _remote_probe_script(target.data_directory), timeout=30)
        facts = json.loads(raw.decode("utf-8"))
    except OperationError:
        raise
    except (AttributeError, UnicodeError, ValueError, TypeError):
        raise OperationError("ops.protection.control_plane_target_preflight") from None
    return _validate_facts(facts)


def _api_vip_is_serving(api_vip, port=6443, *, timeout=2):
    """Detect an HTTPS API listener rather than a TCP-only HAProxy frontend."""
    connection = http.client.HTTPSConnection(
        api_vip, port, context=ssl._create_unverified_context(), timeout=timeout,
    )
    try:
        connection.request("GET", "/readyz", headers={"Accept": "text/plain"})
        response = connection.getresponse()
        response.read(8192)
        # Any HTTP response after TLS means an API-like endpoint is active. A
        # 503 still counts as serving: it is not safe to overwrite a target
        # merely because the current API is unhealthy.
        return True
    except (ConnectionRefusedError, ConnectionResetError, BrokenPipeError,
            ssl.SSLEOFError):
        # An explicit refusal/reset during the HTTPS exchange is how the
        # product's TCP-mode HAProxy reports that no API backend is available.
        return False
    except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError):
        # Unknown TLS, timeout, or protocol results must not authorize a write.
        raise OperationError("ops.error.target") from None
    finally:
        connection.close()


def _resolve_api_vip(api_vip, port=6443):
    try:
        addresses = {row[4][0] for row in socket.getaddrinfo(
            api_vip, port, family=socket.AF_INET, type=socket.SOCK_STREAM,
        )}
        if not addresses:
            raise OSError()
        return tuple(sorted(str(ipaddress.IPv4Address(address)) for address in addresses))
    except (OSError, ipaddress.AddressValueError):
        raise OperationError("ops.error.target") from None


class ControlPlaneRestoreTargetProbe:
    """Collect a safe target report without authorizing or performing restoration."""

    def __init__(self, *, ssh=None, facts_provider=None, api_probe=_api_vip_is_serving,
                 vip_resolver=_resolve_api_vip):
        if facts_provider is not None and ssh is not None:
            raise ValueError("provide either ssh or facts_provider")
        self.facts_provider = facts_provider or (lambda target: _read_facts(ssh or PinnedSSH(), target))
        self.api_probe = api_probe
        self.vip_resolver = vip_resolver

    def inspect(self, manifest, target):
        point = read_manifest(manifest)
        if point["objectKind"] != "control-plane" or "fileName" not in point["artifact"]:
            raise OperationError("ops.protection.invalid")
        return self.inspect_target(target)

    def inspect_target(self, target, *, expected_kubernetes_version=None,
                       source_topology=None, source_host_key_fingerprint=None,
                       expected_api_port=6443):
        if (getattr(target, "restore_target_id", None) is None
                or getattr(target, "isolated", False) is not True
                or not isinstance(getattr(target, "api_vip", None), str)
                or type(expected_api_port) is not int
                or not 1 <= expected_api_port <= 65535):
            raise OperationError("ops.protection.control_plane_target_preflight")
        facts = self.facts_provider(target)
        facts = _validate_facts(facts)
        vip_addresses = self.vip_resolver(target.api_vip, expected_api_port)
        if not isinstance(vip_addresses, (tuple, list)) or not vip_addresses:
            raise OperationError("ops.protection.control_plane_target_preflight")
        try:
            vip_addresses = tuple(sorted({str(ipaddress.IPv4Address(value)) for value in vip_addresses}))
        except (ipaddress.AddressValueError, TypeError):
            raise OperationError("ops.protection.control_plane_target_preflight") from None
        try:
            target_host = str(ipaddress.IPv4Address(target.host))
        except ipaddress.AddressValueError:
            target_host = None
        if source_topology is not None:
            if (not isinstance(source_host_key_fingerprint, str)
                    or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}",
                                        source_host_key_fingerprint)):
                raise OperationError("ops.protection.control_plane_target_preflight")
            try:
                source_node_names = {
                    str(name).casefold() for name, _address in source_topology.node_addresses
                }
                source_addresses = {
                    str(ipaddress.IPv4Address(address))
                    for _node, address in source_topology.node_addresses
                }
                source_vip = str(ipaddress.IPv4Address(source_topology.api_vip))
            except (AttributeError, TypeError, ValueError):
                raise OperationError("ops.protection.integrity") from None
            # Compare observed target interface addresses and every A record for
            # the registered VIP. This prevents DNS aliases from bypassing the
            # source/target isolation gate.
            same_registered_source_host = (
                facts["hostname"].casefold() in source_node_names
                and target.host_key_fingerprint == source_host_key_fingerprint
            )
            if (same_registered_source_host
                    or (source_addresses | {source_vip})
                    & (set(facts["addresses"]) | set(vip_addresses))):
                raise OperationError("ops.protection.control_plane_target_conflict")
        if (target.api_vip == target.host or set(vip_addresses) & set(facts["addresses"])
                or (target_host is not None and target_host not in facts["addresses"])
                or facts["osId"] != "ubuntu" or facts["osVersion"] != "24.04"
                or facts["architecture"] not in ("x86_64", "amd64")
                or facts["clusterStatePresent"] is not False
                or facts["restoreDirectoryState"] not in ("absent", "empty")
                or facts["kubeletState"] not in ("inactive", "not-found")
                or facts["kubeadmVersion"] is None
                or (expected_kubernetes_version is not None
                    and facts["kubeadmVersion"] != expected_kubernetes_version)
                or facts["containerdAvailable"] is not True):
            raise OperationError("ops.protection.control_plane_target_preflight")
        if any(self.api_probe(vip, expected_api_port) is not False for vip in vip_addresses):
            raise OperationError("ops.protection.control_plane_target_preflight")
        return ControlPlaneTargetPreflightReport(
            restore_target_id=target.restore_target_id,
            hostname=facts["hostname"], host=target.host, api_vip=target.api_vip,
            api_port=expected_api_port,
            operating_system=f"{facts['osId']} {facts['osVersion']}",
            architecture=facts["architecture"], kubeadm_version=facts["kubeadmVersion"],
            target_addresses=tuple(facts["addresses"]),
            resolved_api_vip_addresses=tuple(vip_addresses),
            checks=("registered-host-key", "ubuntu-24.04", "x86_64",
                    "kubeadm-version-matches-source" if expected_kubernetes_version
                    else "kubeadm-present",
                    "no-existing-control-plane-state", "restore-directory-empty",
                    "kubelet-inactive", "containerd-present",
                    "api-vip-not-serving-kubernetes-api"),
        )
