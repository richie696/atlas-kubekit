#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Prepare the isolated 0.5.0 recovery-management VM without adding source-cluster credentials.
set -Eeuo pipefail

readonly KUBECTL_VERSION="1.36.6"
readonly KUBECTL_SHA256="29818b6729dc9262b692307470d0558d027725e738be5dd47c760261868a2634"
readonly EXPECTED_ADDRESS="10.20.1.20"
readonly EXPECTED_HOST="atlas-050-manager"
readonly STATE_DIR="/var/lib/atlas-kubekit/restore-manager"
readonly IDENTITY="${STATE_DIR}/age-identity.txt"
KUBECTL_BINARY_FILE=""

fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }

main() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --kubectl-binary-file)
        [ "$#" -ge 2 ] || fail "--kubectl-binary-file requires a path"
        KUBECTL_BINARY_FILE="$2"
        shift
        ;;
      -h|--help)
        printf 'Usage: sudo bash prepare_restore_manager.sh [--kubectl-binary-file FILE]\n'
        return 0
        ;;
      *) fail "unknown argument: $1" ;;
    esac
    shift
  done
  [ "$(id -u)" -eq 0 ] || fail "run through sudo as root"
  [ -r /etc/os-release ] || fail "Ubuntu release metadata is missing"
  . /etc/os-release
  [ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 24.04 ] || fail "only Ubuntu 24.04 is supported"
  [ "$(hostname -s)" = "$EXPECTED_HOST" ] || fail "this script is restricted to VM116 $EXPECTED_HOST"
  ip -4 -o addr show | awk '{print $4}' | grep -Fxq "${EXPECTED_ADDRESS}/24" || fail "this VM does not own ${EXPECTED_ADDRESS}/24"
  [ ! -e /etc/kubernetes/admin.conf ] || fail "source or local-cluster kubeconfig exists on the management VM"
  [ -z "${KUBECONFIG:-}" ] || fail "KUBECONFIG is set; refusing to prepare a source-connected environment"

  local package package_missing=0
  for package in age ca-certificates curl jq python3 postgresql-client-16; do
    if ! dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q 'install ok installed'; then
      package_missing=1
    fi
  done
  if [ "$package_missing" -eq 1 ]; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y age ca-certificates curl jq python3 postgresql-client-16
  fi
  command -v age >/dev/null 2>&1 || fail "age package did not install"
  [[ "$(age --version 2>&1)" == *"1.1.1"* ]] || fail "unexpected age version"

  local existing_version
  existing_version="$(/usr/local/bin/kubectl version --client -o json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["clientVersion"]["gitVersion"])' 2>/dev/null || true)"
  if [ -n "$existing_version" ] && [ "$existing_version" != "v${KUBECTL_VERSION}" ]; then
    fail "unmanaged kubectl version already exists at /usr/local/bin/kubectl"
  fi
  if [ "$existing_version" != "v${KUBECTL_VERSION}" ]; then
    local binary
    binary="$(mktemp /var/tmp/kubectl.XXXXXX)"
    if [ -n "$KUBECTL_BINARY_FILE" ]; then
      [ -f "$KUBECTL_BINARY_FILE" ] && [ ! -L "$KUBECTL_BINARY_FILE" ] || fail "kubectl artifact is unavailable or unsafe"
      install -m 0600 "$KUBECTL_BINARY_FILE" "$binary"
    else
      curl --fail --location --silent --show-error --retry 3 --connect-timeout 20 --max-time 300 \
        -o "$binary" "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/amd64/kubectl"
    fi
    printf '%s  %s\n' "$KUBECTL_SHA256" "$binary" | sha256sum -c - >/dev/null || fail "kubectl SHA-256 mismatch"
    chmod 0755 "$binary"
    mv -f "$binary" /usr/local/bin/kubectl
  fi
  kubectl version --client -o json | python3 -c 'import json,sys; v=json.load(sys.stdin)["clientVersion"]["gitVersion"]; assert v == "v1.36.6", v'

  install -d -o root -g root -m 0700 "$STATE_DIR"
  if [ -L "$IDENTITY" ]; then fail "age identity path is a symlink"; fi
  if [ ! -e "$IDENTITY" ]; then
    age-keygen -o "$IDENTITY" >/dev/null 2>&1
    chown root:root "$IDENTITY"
    chmod 0600 "$IDENTITY"
  fi
  [ -f "$IDENTITY" ] && [ "$(stat -c %u "$IDENTITY")" = 0 ] && [ "$(stat -c %a "$IDENTITY")" = 600 ] || fail "age identity permissions are unsafe"
  age-keygen -y "$IDENTITY" >/dev/null || fail "age identity is unreadable"

  [ ! -e /etc/kubernetes/admin.conf ] || fail "a cluster kubeconfig appeared during provisioning"
  [ -z "${KUBECONFIG:-}" ] || fail "KUBECONFIG is set after provisioning"
  printf 'Recovery manager ready\nUbuntu: %s\nkubectl: %s\nage: %s\nPostgreSQL client: ' \
    "$VERSION_ID" "$KUBECTL_VERSION" "$(age --version 2>&1 | head -n 1)"
  psql --version
  printf 'Age private identity: %s (root-only)\nAge recipient for source-side encryption: ' "$IDENTITY"
  age-keygen -y "$IDENTITY"
  printf 'Kubeconfig: none installed; use only an explicitly selected isolated target config.\n'
}

main "$@"
