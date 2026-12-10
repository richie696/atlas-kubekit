#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Pin an Atlas 0.5.0 lab guest to the dedicated, synchronized NTP server.
set -euo pipefail

NTP_SERVER="10.20.1.45"
CONFIRMATION="${1:-}"
CONFIG_DIR="/etc/systemd/timesyncd.conf.d"
CONFIG_FILE="${CONFIG_DIR}/atlas-e0.conf"

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

[[ "$(id -u)" -eq 0 ]] || fail 'Run as root inside an Atlas lab guest.'
[[ "$CONFIRMATION" == "SYNC-NTP-ATLAS-E0-${NTP_SERVER}" ]] \
  || fail "Explicit confirmation required: SYNC-NTP-ATLAS-E0-${NTP_SERVER}"
. /etc/os-release
[[ "${ID:-}" == ubuntu ]] || fail 'Only Ubuntu guests are supported.'
ip -4 -o addr show | awk '{print $4}' | grep -Eq '^10\.20\.1\.[0-9]+/24$' \
  || fail 'Guest must have an address in 10.20.1.0/24.'

install -d -m 0755 "$CONFIG_DIR"
if [[ -L "$CONFIG_FILE" ]]; then fail 'Refusing a symlinked NTP configuration.'; fi
cat > "$CONFIG_FILE" <<EOF
[Time]
NTP=${NTP_SERVER}
FallbackNTP=
EOF
chmod 0644 "$CONFIG_FILE"
timedatectl set-timezone Etc/UTC
timedatectl set-ntp true
systemctl restart systemd-timesyncd.service

for _ in $(seq 1 90); do
  if [[ "$(timedatectl show --property=NTPSynchronized --value)" == yes ]]; then
    status="$(timedatectl timesync-status --no-pager 2>/dev/null || true)"
    grep -Fq "$NTP_SERVER" <<<"$status" || fail 'Clock reports synchronized, but the selected source is not the lab NTP server.'
    info "Clock synchronized from ${NTP_SERVER}."
    timedatectl status --no-pager
    exit 0
  fi
  sleep 2
done
journalctl -u systemd-timesyncd.service -n 20 --no-pager >&2 || true
fail "systemd-timesyncd did not synchronize from ${NTP_SERVER} within 180 seconds."
