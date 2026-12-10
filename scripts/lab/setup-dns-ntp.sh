#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Configure the isolated Atlas 0.5.0 lab DNS/NTP VM (10.20.1.45).
set -euo pipefail

EXPECTED_ADDRESS="10.20.1.45"
CONFIRMATION="${1:-}"

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

[[ "$(id -u)" -eq 0 ]] || fail 'Run as root inside the dedicated lab DNS/NTP guest.'
[[ "$CONFIRMATION" == "CONFIGURE-ATLAS-LAB-DNS-NTP-${EXPECTED_ADDRESS}" ]] \
  || fail "Explicit confirmation required: CONFIGURE-ATLAS-LAB-DNS-NTP-${EXPECTED_ADDRESS}"
[[ -r /etc/os-release ]] || fail 'Cannot identify the guest operating system.'
. /etc/os-release
[[ "${ID:-}" == ubuntu ]] || fail 'Only Ubuntu guests are supported.'
ip -o -4 addr show | awk '{print $4}' | grep -Fxq "${EXPECTED_ADDRESS}/24" \
  || fail "Guest must own ${EXPECTED_ADDRESS}/24 before DNS/NTP configuration."

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y chrony dnsmasq dnsutils

systemctl disable --now systemd-timesyncd.service >/dev/null 2>&1 || true
install -d -m 0755 /etc/dnsmasq.d/atlas-records /etc/chrony/conf.d
cat > /etc/dnsmasq.d/atlas-lab.conf <<'EOF'
interface=eth0
listen-address=127.0.0.1,10.20.1.45
bind-dynamic
domain-needed
bogus-priv
no-resolv
server=223.5.5.5
server=223.6.6.6
cache-size=1000
local=/home.arpa/
conf-dir=/etc/dnsmasq.d/atlas-records,*.conf
EOF
cat > /etc/dnsmasq.d/atlas-records/local.conf <<'EOF'
host-record=dns.home.arpa,10.20.1.45
host-record=router.home.arpa,10.20.1.1
EOF
cat > /etc/chrony/conf.d/atlas-lab.conf <<'EOF'
server ntp.aliyun.com iburst
server ntp1.aliyun.com iburst
allow 10.20.1.0/24
bindaddress 10.20.1.45
makestep 1.0 3
EOF
chmod 0644 /etc/dnsmasq.d/atlas-lab.conf /etc/dnsmasq.d/atlas-records/local.conf /etc/chrony/conf.d/atlas-lab.conf
timedatectl set-timezone Etc/UTC
dnsmasq --test
chronyd -p >/dev/null
systemctl enable --now chrony.service dnsmasq.service
systemctl restart chrony.service dnsmasq.service

dig +time=3 +tries=1 +short @127.0.0.1 router.home.arpa | grep -Fxq '10.20.1.1' \
  || fail 'Local router.home.arpa DNS record did not resolve.'
dig +time=3 +tries=1 +short @10.20.1.45 www.baidu.com | grep -Eq '^[0-9.]+$' \
  || fail 'Public DNS forwarding through 223.5.5.5/223.6.6.6 failed.'
ss -lun | grep -Eq '10\.20\.1\.45:53|0\.0\.0\.0:53' || fail 'DNS UDP/53 is not listening.'
ss -lun | grep -Eq '10\.20\.1\.45:123|0\.0\.0\.0:123' || fail 'NTP UDP/123 is not listening.'
chronyc waitsync 18 0.5 || {
  chronyc sources -v >&2 || true
  fail 'Chrony did not synchronize within 180 seconds; inspect outbound UDP/123 and upstream reachability.'
}
chronyc tracking
timedatectl show -p NTPSynchronized | grep -Fxq 'NTPSynchronized=yes' \
  || fail 'The guest has not reported synchronized time.'
systemctl is-active --quiet chrony.service dnsmasq.service || fail 'DNS/NTP service health check failed.'
info 'Atlas lab DNS/NTP is active: DNS forwards to 223.5.5.5/223.6.6.6; chrony is synchronized and serves 10.20.1.0/24.'
