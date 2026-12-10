#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Temporarily blackhole only the isolated source-cluster endpoints on VM116.
set -Eeuo pipefail

readonly SOURCE_ADDRESSES=(10.20.1.22 10.20.1.23 10.20.1.24 10.20.1.25 10.20.1.30)
readonly ROUTE_METRIC=1
installed=()
route_preflight_complete=0

cleanup() {
  local status=$? cleanup_failed=0 address index
  trap - EXIT HUP INT TERM
  set +e
  for ((index=${#installed[@]}-1; index>=0; index--)); do
    address="${installed[$index]}"
    sudo -n ip -4 route del blackhole "$address/32" metric "$ROUTE_METRIC" \
      >/dev/null 2>&1 || cleanup_failed=1
  done
  if [[ "$route_preflight_complete" -eq 1 ]]; then
    for address in "${SOURCE_ADDRESSES[@]}"; do
      if [[ -n "$(sudo -n ip -4 route show exact "$address/32" 2>/dev/null)" ]]; then
        cleanup_failed=1
      fi
    done
  fi
  if [[ "$cleanup_failed" -eq 1 ]]; then
    printf 'Could not prove removal of temporary source-cluster routes.\n' >&2
    [[ "$status" -ne 0 ]] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

[[ "$(id -u)" -ne 0 ]] || {
  printf 'Run this wrapper as the unprivileged manager account.\n' >&2
  exit 2
}
[[ "$#" -gt 1 && "$1" == "--" ]] || {
  printf 'Expected -- followed by the recovery-catalog runner command.\n' >&2
  exit 2
}
shift
sudo -n ip -4 route show >/dev/null
for address in "${SOURCE_ADDRESSES[@]}"; do
  existing="$(sudo -n ip -4 route show exact "$address/32")"
  [[ -z "$existing" ]] || {
    printf 'Refusing to replace an existing exact route for %s.\n' "$address" >&2
    exit 2
  }
done
route_preflight_complete=1

for address in "${SOURCE_ADDRESSES[@]}"; do
  sudo -n ip -4 route add blackhole "$address/32" metric "$ROUTE_METRIC"
  installed+=("$address")
done

for address in "${SOURCE_ADDRESSES[@]}"; do
  route="$(sudo -n ip -4 route show exact "$address/32")"
  awk -v address="$address" -v metric="$ROUTE_METRIC" \
    '$1 == "blackhole" && $2 == address {
      for (field_idx = 3; field_idx < NF; field_idx++) {
        if ($field_idx == "metric" && $(field_idx + 1) == metric) found = 1
      }
    }
    END { exit !found }' <<<"$route" || {
    printf 'Source endpoint %s is not isolated by the temporary route.\n' "$address" >&2
    exit 1
  }
done
store_route="$(ip -4 route get 10.20.1.21 2>&1)"
[[ "$store_route" == *' dev '* && "$store_route" != *blackhole* ]] || {
  printf 'The S3 host route was unexpectedly blocked.\n' >&2
  exit 1
}

"$@"
