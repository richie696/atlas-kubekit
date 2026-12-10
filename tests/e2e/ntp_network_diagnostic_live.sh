#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Read-only VM117 NTP routing and host-firewall diagnostic.
set -Eeuo pipefail

readonly HOST="ubuntu@10.20.1.21"
readonly HOST_ADDRESS="10.20.1.21"
readonly FINGERPRINT="${ATLAS_E0_S3_HOSTKEY_SHA256:-}"

if [[ ! -r "${ATLAS_E0_SSH_CONFIG:-}" ]]; then
  printf 'Set ATLAS_E0_SSH_CONFIG to the SSH authentication config.\n' >&2
  exit 2
fi

# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"
atlas_e0_pin_ssh_host "$HOST_ADDRESS" "$FINGERPRINT"
trap atlas_e0_clear_ssh_pin EXIT

atlas_e0_ssh -o ConnectTimeout=10 "$HOST" bash -s <<'REMOTE'
set -u
printf '%s\n' '=== identity and clock ==='
hostname
date -u +%Y-%m-%dT%H:%M:%SZ
timedatectl show -p NTP -p NTPSynchronized --value 2>/dev/null || true
chronyc tracking 2>/dev/null | sed -n '/Reference ID/p;/Stratum/p;/Ref time/p;/Leap status/p' || true
printf '%s\n' '=== configured time sources ==='
chronyc sources -n 2>/dev/null || true
printf '%s\n' '=== resolver and IPv4 route ==='
getent ahostsv4 ntp.ubuntu.com 2>/dev/null | awk '!seen[$1]++ {print $1}' | head -5 || true
for address in 91.189.91.157 185.125.190.56 119.28.206.193; do
  printf '%s: ' "$address"
  ip -4 route get "$address" 2>&1 | head -1 || true
done
printf '%s\n' '=== host firewall status ==='
if command -v ufw >/dev/null 2>&1; then sudo -n ufw status verbose 2>&1 || true; else printf '%s\n' 'ufw: not installed'; fi
if command -v iptables >/dev/null 2>&1; then sudo -n iptables -S OUTPUT 2>&1 || true; else printf '%s\n' 'iptables: not installed'; fi
if command -v ip6tables >/dev/null 2>&1; then sudo -n ip6tables -S OUTPUT 2>&1 || true; else printf '%s\n' 'ip6tables: not installed'; fi
if command -v nft >/dev/null 2>&1; then
  sudo -n nft list ruleset 2>&1 | awk '/chain output[[:space:]]*\{/ {inside=1} inside {print} inside && /^[[:space:]]*}/ {inside=0}'
else
  printf '%s\n' 'nft: not installed'
fi
systemctl is-active nftables 2>&1 || true
printf '%s\n' '=== NTP service ==='
systemctl is-active chrony 2>&1 || true
systemctl is-enabled chrony 2>&1 || true
REMOTE
