#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Pin a single SSH host key only after matching a fingerprint verified through
# an authenticated management path such as the VM console or hypervisor guest agent.

atlas_e0_pin_ssh_host() {
  local address="$1" expected_fingerprint="$2" pin_dir scan fingerprint key_count
  [[ "$address" =~ ^[0-9.]+$ ]] || {
    printf 'SSH pinning requires a literal IPv4 address.\n' >&2
    return 2
  }
  [[ "$expected_fingerprint" =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || {
    printf 'A console-verified SHA256 host fingerprint is required.\n' >&2
    return 2
  }
  pin_dir="$(mktemp -d "${TMPDIR:-/tmp}/atlas-e0-ssh-pin.XXXXXX")" || return
  chmod 0700 "$pin_dir"
  scan="$pin_dir/scan"
  if ! ssh-keyscan -T 5 -t ed25519 "$address" 2>/dev/null >"$scan"; then
    rm -rf -- "$pin_dir"
    printf 'Could not read the SSH host key for %s.\n' "$address" >&2
    return 1
  fi
  key_count="$(ssh-keygen -lf "$scan" 2>/dev/null | wc -l | tr -d ' ')"
  if [ "$key_count" != 1 ]; then
    rm -rf -- "$pin_dir"
    printf 'Expected exactly one ED25519 host key for %s.\n' "$address" >&2
    return 1
  fi
  fingerprint="$(ssh-keygen -lf "$scan" 2>/dev/null | awk 'NR == 1 {print $2}')"
  if [ "$fingerprint" != "$expected_fingerprint" ]; then
    rm -rf -- "$pin_dir"
    printf 'SSH fingerprint mismatch for %s; no connection was made.\n' "$address" >&2
    return 1
  fi
  chmod 0600 "$scan"
  ATLAS_E0_PIN_DIR="$pin_dir"
  ATLAS_E0_PIN_KNOWN_HOSTS="$scan"
}

atlas_e0_ssh() {
  : "${ATLAS_E0_SSH_CONFIG:?Set ATLAS_E0_SSH_CONFIG to the SSH authentication config.}"
  [ -r "$ATLAS_E0_SSH_CONFIG" ] || {
    printf 'SSH authentication config is not readable.\n' >&2
    return 2
  }
  ssh -F "$ATLAS_E0_SSH_CONFIG" \
    -o BatchMode=yes \
    -o StrictHostKeyChecking=yes \
    -o GlobalKnownHostsFile=/dev/null \
    -o "UserKnownHostsFile=$ATLAS_E0_PIN_KNOWN_HOSTS" \
    "$@"
}

atlas_e0_clear_ssh_pin() {
  if [ -n "${ATLAS_E0_PIN_DIR:-}" ]; then
    rm -rf -- "$ATLAS_E0_PIN_DIR"
  fi
}
