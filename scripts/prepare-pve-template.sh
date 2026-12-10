#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Prepare a generic Ubuntu 24.04 guest for reuse as a Proxmox cloud-init template.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: sudo bash prepare-pve-template.sh --check|--prepare|--seal

  --check    Read-only check of template prerequisites and current state.
  --prepare  Install QEMU Guest Agent, enable NoCloud, and remove installer
             cloud-init overrides without changing the running network.
  --seal     Clear per-machine identity and static installer network, then
             power off for Proxmox conversion. This is the final guest action.
EOF
}

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

mode="${1:-}"
case "$mode" in
  --help|-h) usage; exit 0 ;;
  --check|--prepare|--seal) ;;
  *) usage >&2; exit 2 ;;
esac

require_platform() {
  [[ "$(id -u)" -eq 0 ]] || fail 'Run with sudo/root.'
  [[ -r /etc/os-release ]] || fail 'Cannot identify the operating system.'
  # shellcheck disable=SC1091
  . /etc/os-release
  [[ "${ID:-}" == ubuntu && "${VERSION_ID:-}" == 24.04 ]] || fail 'Requires Ubuntu 24.04 LTS.'
  [[ "$(dpkg --print-architecture)" == amd64 ]] || fail 'Requires amd64.'
}

require_unconfigured_node() {
  [[ ! -e /var/lib/k8s-deploy/node.conf ]] || fail 'A KubeKit node identity already exists; refusing to seal a configured node.'
  [[ ! -e /var/lib/k8s-deploy/ready ]] || fail 'KubeKit node preparation is complete; refusing to seal a configured node.'
  [[ ! -e /etc/kubernetes ]] || fail 'Kubernetes state exists; refusing to seal a configured node.'
  [[ ! -e /var/lib/etcd/member ]] || fail 'etcd state exists; refusing to seal a configured node.'
}

installer_netplan_files() {
  local file
  shopt -s nullglob
  local files=(/etc/netplan/*.yaml /etc/netplan/*.yml)
  shopt -u nullglob
  ((${#files[@]} <= 1)) || fail 'Found multiple netplan files; inspect them before creating a generic template.'
  if ((${#files[@]} == 1)); then
    [[ "${files[0]}" == /etc/netplan/50-cloud-init.yaml ]] || fail "Unexpected netplan file ${files[0]}; refusing to remove custom network configuration."
  fi
}

is_installed() {
  dpkg-query -W -f='${db:Status-Abbrev}' "$1" 2>/dev/null | grep -q '^ii '
}

qemu_agent_device_present() {
  [[ -e /dev/virtio-ports/org.qemu.guest_agent.0 ]]
}

check_state() {
  local failed=0
  if is_installed cloud-init && [[ ! -e /etc/cloud/cloud-init.disabled ]]; then
    info 'cloud-init is installed and not disabled.'
  else
    printf '[MISSING] cloud-init must be installed and enabled.\n'
    failed=1
  fi
  if is_installed qemu-guest-agent && qemu_agent_device_present \
      && systemctl is-active --quiet qemu-guest-agent.service; then
    info 'QEMU Guest Agent is installed and active.'
  elif is_installed qemu-guest-agent && ! qemu_agent_device_present; then
    info 'QEMU Guest Agent is installed; the PVE virtio port will appear after enabling agent=1 and rebooting the guest.'
  else
    printf '[MISSING] QEMU Guest Agent package must be installed.\n'
    failed=1
  fi
  if systemctl is-active --quiet ssh.service; then
    info 'OpenSSH Server is active for cloned validation nodes.'
  else
    printf '[MISSING] OpenSSH Server must be active.\n'
    failed=1
  fi
  if [[ -r /etc/cloud/cloud.cfg.d/99-atlas-kubekit-pve-template.cfg ]] \
      && grep -Eq 'datasource_list:[[:space:]]*\[[^]]*NoCloud' /etc/cloud/cloud.cfg.d/99-atlas-kubekit-pve-template.cfg \
      && ! grep -Eq 'datasource_list:[[:space:]]*\[[^]]*None' /etc/cloud/cloud.cfg.d/99-atlas-kubekit-pve-template.cfg; then
    info 'NoCloud is configured as the Proxmox metadata source.'
  else
    printf '[MISSING] NoCloud cloud-init configuration is absent or invalid.\n'
    failed=1
  fi
  if [[ ! -e /etc/cloud/cloud.cfg.d/90-installer-network.cfg && ! -e /etc/cloud/cloud.cfg.d/99-installer.cfg ]]; then
    info 'Ubuntu installer cloud-init overrides are removed.'
  else
    printf '[MISSING] Ubuntu installer cloud-init overrides remain.\n'
    failed=1
  fi
  if [[ ! -e /var/lib/k8s-deploy/node.conf && ! -e /var/lib/k8s-deploy/ready \
        && ! -e /etc/kubernetes && ! -e /var/lib/etcd/member ]]; then
    info 'No KubeKit node or cluster identity is present.'
  else
    printf '[ERROR] KubeKit node or cluster identity is present.\n'
    failed=1
  fi
  if ((failed)); then
    return 1
  fi
  info 'Guest prerequisites are ready. Run --seal only after reviewing the Proxmox clone plan.'
}

prepare() {
  require_platform
  require_unconfigured_node
  info 'Installing base SSH, cloud-init, and QEMU Guest Agent packages.'
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y cloud-init qemu-guest-agent openssh-server openssh-client sudo netplan.io curl ca-certificates gnupg python3

  rm -f /etc/cloud/cloud-init.disabled
  # These files force the installer's static IP and the NoCloud-incompatible
  # DataSourceNone/user-data onto every clone.
  rm -f /etc/cloud/cloud.cfg.d/90-installer-network.cfg /etc/cloud/cloud.cfg.d/99-installer.cfg
  cat > /etc/cloud/cloud.cfg.d/99-atlas-kubekit-pve-template.cfg <<'EOF'
datasource_list: [ NoCloud ]
preserve_hostname: false
manage_etc_hosts: true
ssh_deletekeys: true
ssh_genkeytypes: [ ed25519 ]
EOF
  chmod 644 /etc/cloud/cloud.cfg.d/99-atlas-kubekit-pve-template.cfg
  if qemu_agent_device_present; then
    systemctl start qemu-guest-agent.service
  else
    info 'QEMU Guest Agent will start automatically after PVE enables agent=1 and the guest reboots.'
  fi
  systemctl enable --now ssh.service
  python3 - <<'PY'
import yaml
with open('/etc/cloud/cloud.cfg.d/99-atlas-kubekit-pve-template.cfg', encoding='utf-8') as stream:
    config = yaml.safe_load(stream)
if config.get('datasource_list') != ['NoCloud']:
    raise SystemExit('Unexpected datasource_list in template cloud-init config.')
PY
  check_state
  info 'Prepared. The current network remains active until --seal.'
}

seal() {
  require_platform
  require_unconfigured_node
  check_state || fail 'Guest prerequisites are not ready; refusing to seal.'
  qemu_agent_device_present || fail 'PVE agent=1 virtio port is absent; run scripts/proxmox/enable-template-agent.sh --configure, reboot, then rerun --seal.'
  systemctl is-active --quiet qemu-guest-agent.service || fail 'QEMU Guest Agent is not active; refusing to seal.'
  installer_netplan_files
  info 'Clearing cloud-init instance state, machine-id, static installer network, SSH host keys, and shell history.'
  cloud-init clean --logs --seed --machine-id --configs all
  rm -f /etc/netplan/50-cloud-init.yaml
  rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub
  rm -f /home/ubuntu/.bash_history /root/.bash_history
  [[ "$(cat /etc/machine-id)" == uninitialized ]] || fail 'machine-id did not reset; refusing to power off.'
  [[ ! -e /etc/ssh/ssh_host_ed25519_key ]] || fail 'SSH host private key remains; refusing to power off.'
  shopt -s nullglob
  local remaining_netplan=(/etc/netplan/*.yaml /etc/netplan/*.yml)
  shopt -u nullglob
  ((${#remaining_netplan[@]} == 0)) || fail 'Netplan files remain after sealing; inspect before conversion.'
  sync
  info 'Guest sealed. Powering off now; configure a per-clone IP in Proxmox Cloud-Init before first boot.'
  systemctl poweroff --no-block
}

case "$mode" in
  --check)
    require_unconfigured_node
    check_state
    ;;
  --prepare)
    prepare
    ;;
  --seal)
    seal
    ;;
esac
