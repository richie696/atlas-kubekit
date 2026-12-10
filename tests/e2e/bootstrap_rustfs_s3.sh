#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Provision the dedicated 0.5.0 S3 lab VM. This is intentionally not a production HA setup.
set -Eeuo pipefail

readonly RUSTFS_VERSION="1.0.7"
readonly PACKAGE_NAME="rustfs-linux-x86_64-gnu-v${RUSTFS_VERSION}.deb"
readonly PACKAGE_URL="https://github.com/rustfs/rustfs/releases/download/${RUSTFS_VERSION}/${PACKAGE_NAME}"
readonly PACKAGE_SHA256="42b1b9c78d1a661353b244aa64c04799993469d449873f7939c2293795929917"
readonly EXPECTED_ADDRESS="10.20.1.21"
readonly DATA_MOUNT="/data/rustfs"
readonly DISK_LABEL="atlas-e0-s3"
readonly CONFIG="/etc/default/rustfs"
readonly OWNER_MARKER="# Managed by Atlas KubeKit 0.5.0 E0 RustFS bootstrap"
readonly STATE_DIR="/var/lib/atlas-kubekit/e0-s3"
readonly STATE_FILE="${STATE_DIR}/state.json"

DEVICE="/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1"
PACKAGE_PATH=""
INITIALIZE_EMPTY_DISK=0
ACTION="install"

fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$1"; }

usage() {
  cat <<'EOF'
Usage:
  sudo bash bootstrap_rustfs_s3.sh --initialize-empty-disk [--data-device DEVICE] [--package-path FILE]
  sudo bash bootstrap_rustfs_s3.sh --status

Only the first command may initialize an unformatted data disk. Initialization
requires this explicit flag and still refuses filesystems, signatures,
partitions, mounted devices, and the root disk. The script pins RustFS 1.0.7
to the SHA-256 published for the official amd64 Debian package.
EOF
}

require_root() {
  [ "$(id -u)" -eq 0 ] || fail "run through sudo as root"
  [ -r /etc/os-release ] || fail "Ubuntu release metadata is missing"
  . /etc/os-release
  [ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 24.04 ] || fail "only Ubuntu 24.04 is supported by this lab script"
  [ "$(uname -m)" = x86_64 ] || fail "the pinned RustFS package requires x86_64"
  for tool in awk blkid blockdev curl dpkg-deb dpkg-query findmnt install ip lsblk mkfs.ext4 mount readlink sha256sum systemctl wipefs; do
    command -v "$tool" >/dev/null 2>&1 || fail "required command not found: $tool"
  done
}

state_matches() {
  [ -f "$STATE_FILE" ] || return 1
  python3 - "$STATE_FILE" "$DEVICE_REAL" "$DISK_UUID" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
try:
    value = json.loads(p.read_text())
except (OSError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if value.get("device") == sys.argv[2] and value.get("uuid") == sys.argv[3]
                 and value.get("version") == "1.0.7" else 1)
PY
}

status() {
  systemctl is-active --quiet rustfs || fail "rustfs service is not active"
  findmnt --mountpoint "$DATA_MOUNT" >/dev/null || fail "RustFS data mount is missing"
  curl --fail --silent --show-error --max-time 5 "http://${EXPECTED_ADDRESS}:9000/health/ready" >/dev/null || fail "S3 API readiness failed"
  printf 'RustFS %s is ready\nS3 endpoint: http://%s:9000\nConsole: SSH tunnel to 127.0.0.1:9001\nData mount: %s\n' \
    "$RUSTFS_VERSION" "$EXPECTED_ADDRESS" "$DATA_MOUNT"
}

parse_args() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --initialize-empty-disk) INITIALIZE_EMPTY_DISK=1 ;;
      --status) ACTION="status" ;;
      --data-device) [ "$#" -ge 2 ] || fail "--data-device requires a path"; DEVICE="$2"; shift ;;
      --package-path) [ "$#" -ge 2 ] || fail "--package-path requires a path"; PACKAGE_PATH="$2"; shift ;;
      -h|--help) usage; exit 0 ;;
      *) fail "unknown argument: $1" ;;
    esac
    shift
  done
}

install_s3() {
  local root_devices tree mount_source mount_target fs_type label uuid fstab_tmp package_tmp active_config
  [ "$INITIALIZE_EMPTY_DISK" -eq 1 ] || fail "install requires explicit --initialize-empty-disk confirmation"
  [ "$(hostname -s)" = atlas-050-s3 ] || fail "this script is restricted to VM117 atlas-050-s3"
  ip -4 -o addr show | awk '{print $4}' | grep -Fxq "${EXPECTED_ADDRESS}/24" || fail "this VM does not own ${EXPECTED_ADDRESS}/24"
  [ -b "$DEVICE" ] || fail "data device is not a block device: $DEVICE"
  DEVICE_REAL="$(readlink -f "$DEVICE")"
  [ -b "$DEVICE_REAL" ] || fail "resolved data device is not a block device"
  local device_size
  device_size="$(blockdev --getsize64 "$DEVICE_REAL")"
  [ "$device_size" -ge 180000000000 ] && [ "$device_size" -le 220000000000 ] || fail "dedicated S3 disk size is outside the expected 200 GB range"

  root_devices="$(lsblk -s -nrpo NAME "$(findmnt -n -o SOURCE /)" 2>/dev/null || true)"
  printf '%s\n' "$root_devices" | grep -Fxq "$DEVICE_REAL" && fail "refusing to format a device backing the root filesystem"
  tree="$(lsblk -nrpo NAME "$DEVICE_REAL")"
  [ "$(printf '%s\n' "$tree" | wc -l | tr -d ' ')" = 1 ] || fail "data device has child partitions; refusing to modify it"

  mount_source="$(findmnt -rn -S "$DEVICE_REAL" -o SOURCE 2>/dev/null || true)"
  mount_target="$(findmnt -rn -S "$DEVICE_REAL" -o TARGET 2>/dev/null || true)"
  [ -z "$mount_source" ] || [ "$mount_target" = "$DATA_MOUNT" ] || fail "data device is mounted elsewhere: $mount_target"
  fs_type="$(blkid -s TYPE -o value "$DEVICE_REAL" 2>/dev/null || true)"
  label="$(blkid -s LABEL -o value "$DEVICE_REAL" 2>/dev/null || true)"
  uuid="$(blkid -s UUID -o value "$DEVICE_REAL" 2>/dev/null || true)"

  if [ -z "$fs_type" ] && [ -z "$label" ] && [ -z "$uuid" ]; then
    local signatures
    signatures="$(wipefs -n --noheadings --output TYPE "$DEVICE_REAL" 2>/dev/null | tr -d '[:space:]' || true)"
    [ -z "$signatures" ] || fail "unrecognized disk signature detected; refusing to erase it"
    info "initializing verified blank dedicated data disk $DEVICE_REAL"
    mkfs.ext4 -F -L "$DISK_LABEL" "$DEVICE_REAL"
    fs_type="$(blkid -s TYPE -o value "$DEVICE_REAL")"
    label="$(blkid -s LABEL -o value "$DEVICE_REAL")"
    uuid="$(blkid -s UUID -o value "$DEVICE_REAL")"
  else
    [ "$fs_type" = ext4 ] && [ "$label" = "$DISK_LABEL" ] && [ -n "$uuid" ] || fail "existing device is not the owned ext4 $DISK_LABEL filesystem"
    info "resuming with the existing owned data filesystem"
  fi
  DEVICE_REAL="$DEVICE_REAL"
  DISK_UUID="$uuid"

  if [ -f "$STATE_FILE" ]; then
    state_matches || fail "existing E0 state belongs to another disk or package version"
  elif dpkg-query -W -f='${Status}' rustfs 2>/dev/null | grep -q 'install ok installed'; then
    fail "RustFS package exists without this bootstrap's ownership state; refusing adoption"
  fi

  if [ -e "$DATA_MOUNT" ] && [ ! -d "$DATA_MOUNT" ]; then fail "$DATA_MOUNT exists and is not a directory"; fi
  install -d -m 0750 "$DATA_MOUNT"
  local existing_mount
  existing_mount="$(findmnt -n -o SOURCE --mountpoint "$DATA_MOUNT" 2>/dev/null || true)"
  if [ -n "$existing_mount" ]; then
    [ "$(readlink -f "$existing_mount")" = "$DEVICE_REAL" ] || fail "$DATA_MOUNT is mounted from a different device"
  else
    if [ -n "$(find "$DATA_MOUNT" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
      fail "$DATA_MOUNT contains data while not mounted; refusing to hide it"
    fi
    if grep -Eq "^[^#].*[[:space:]]${DATA_MOUNT//\//\\/}[[:space:]]" /etc/fstab; then
      grep -Eq "^UUID=${uuid}[[:space:]]+${DATA_MOUNT//\//\\/}[[:space:]]+ext4([[:space:]]|$)" /etc/fstab || fail "/etc/fstab already assigns $DATA_MOUNT to another filesystem"
    else
      fstab_tmp="$(mktemp /etc/.fstab.atlas-e0.XXXXXX)"
      cp -a /etc/fstab "$fstab_tmp"
      printf '\n# Atlas KubeKit 0.5.0 E0 RustFS data disk\nUUID=%s %s ext4 defaults,nofail,x-systemd.device-timeout=15s 0 2\n' "$uuid" "$DATA_MOUNT" >> "$fstab_tmp"
      cat "$fstab_tmp" > /etc/fstab
      rm -f "$fstab_tmp"
    fi
    mount "$DATA_MOUNT"
  fi
  [ "$(findmnt -n -o FSTYPE --mountpoint "$DATA_MOUNT")" = ext4 ] || fail "mounted RustFS data path is not ext4"
  [ "$(findmnt -n -o UUID --mountpoint "$DATA_MOUNT")" = "$uuid" ] || fail "mounted UUID does not match the dedicated disk"

  install -d -m 0700 "$STATE_DIR"
  if [ ! -f "$STATE_FILE" ]; then
    printf '{"device":"%s","uuid":"%s","version":"%s"}\n' "$DEVICE_REAL" "$uuid" "$RUSTFS_VERSION" > "$STATE_FILE"
    chmod 0600 "$STATE_FILE"
  fi

  if ! dpkg-query -W -f='${Status}' rustfs 2>/dev/null | grep -q 'install ok installed'; then
    if [ -z "$PACKAGE_PATH" ]; then
      package_tmp="$(mktemp "/var/tmp/rustfs-${RUSTFS_VERSION}.XXXXXX.deb")"
      curl --fail --location --silent --show-error --retry 3 --connect-timeout 20 --max-time 600 -o "$package_tmp" "$PACKAGE_URL"
      PACKAGE_PATH="$package_tmp"
    fi
    [ -f "$PACKAGE_PATH" ] && [ ! -L "$PACKAGE_PATH" ] || fail "RustFS package file is unavailable or unsafe"
    printf '%s  %s\n' "$PACKAGE_SHA256" "$PACKAGE_PATH" | sha256sum -c - >/dev/null || fail "RustFS package SHA-256 mismatch"
    [ "$(dpkg-deb -f "$PACKAGE_PATH" Package)" = rustfs ] || fail "unexpected Debian package name"
    [ "$(dpkg-deb -f "$PACKAGE_PATH" Version)" = "$RUSTFS_VERSION" ] || fail "unexpected RustFS package version"
    dpkg -i "$PACKAGE_PATH"
    [ -z "${package_tmp:-}" ] || rm -f "$package_tmp"
  else
    [ "$(dpkg-query -W -f='${Version}' rustfs)" = "$RUSTFS_VERSION" ] || fail "another RustFS version is installed; refusing to replace it"
  fi

  [ -x /usr/bin/rustfs ] || fail "RustFS server binary is missing"
  if [ -f "$CONFIG" ] && ! grep -Fqx "$OWNER_MARKER" "$CONFIG"; then
    active_config="$(grep -E '^[[:space:]]*RUSTFS_(ACCESS_KEY|SECRET_KEY|ADDRESS|VOLUMES)=' "$CONFIG" || true)"
    [ -z "$active_config" ] || fail "RustFS config has unowned active settings; refusing to overwrite"
  fi
  if ! grep -Fqx "$OWNER_MARKER" "$CONFIG" 2>/dev/null; then
    local access_key secret_key
    command -v openssl >/dev/null 2>&1 || fail "openssl is required to generate non-default RustFS credentials"
    access_key="$(openssl rand -hex 16 | tr '[:lower:]' '[:upper:]')"
    secret_key="$(openssl rand -hex 32)"
    local config_tmp
    config_tmp="$(mktemp /etc/default/.rustfs.atlas-e0.XXXXXX)"
    {
      printf '%s\n' "$OWNER_MARKER"
      printf 'RUSTFS_ACCESS_KEY=%s\nRUSTFS_SECRET_KEY=%s\n' "$access_key" "$secret_key"
      printf 'RUSTFS_VOLUMES=%s\n' "$DATA_MOUNT"
      printf 'RUSTFS_ADDRESS=%s:9000\n' "$EXPECTED_ADDRESS"
      printf 'RUSTFS_CONSOLE_ADDRESS=127.0.0.1:9001\n'
      printf 'RUSTFS_CONSOLE_ENABLE=true\nRUSTFS_OBS_LOGGER_LEVEL=error\nRUSTFS_OBS_LOG_DIRECTORY=/var/log/rustfs/\n'
    } > "$config_tmp"
    chmod 0600 "$config_tmp"
    chown root:root "$config_tmp"
    mv -f "$config_tmp" "$CONFIG"
  fi

  chown rustfs:rustfs "$DATA_MOUNT" /var/log/rustfs
  chmod 0750 "$DATA_MOUNT"
  systemctl daemon-reload
  systemctl enable rustfs >/dev/null
  systemctl restart rustfs
  local attempt
  for attempt in $(seq 1 60); do
    if curl --fail --silent --max-time 5 "http://${EXPECTED_ADDRESS}:9000/health/ready" >/dev/null; then break; fi
    sleep 2
  done
  curl --fail --silent --show-error --max-time 5 "http://${EXPECTED_ADDRESS}:9000/health/ready" >/dev/null || {
    journalctl -u rustfs -n 40 --no-pager >&2 || true
    fail "RustFS did not become ready"
  }
  [ "$(systemctl is-active rustfs)" = active ] || fail "RustFS systemd unit is not active"
  status
}

main() {
  parse_args "$@"
  require_root
  if [ "$ACTION" = status ]; then status; else install_s3; fi
}

main "$@"
