# SPDX-License-Identifier: MIT
# Shared deployment preflight for node clock synchronization.

# Require each Kubernetes node's systemd clock-synchronization state before
# kubeadm init/join. `run` and `die` are supplied by 02-deploy-cluster.sh.
atlas_deploy_require_time_sync() {
  local node="$1" attempts="${2:-30}" attempt state
  [[ "$attempts" =~ ^[1-9][0-9]*$ ]] || die "Invalid time-sync preflight attempt count: $attempts"

  for ((attempt = 1; attempt <= attempts; attempt++)); do
    state="$(run "$node" 'timedatectl show -p NTPSynchronized --value 2>/dev/null || true' | tr -d '\r')"
    if [ "$state" = yes ]; then
      printf '  OK %s clock is synchronized\n' "$node"
      return 0
    fi
    if ((attempt < attempts)); then sleep 2; fi
  done

  die "$node clock is not synchronized after $((attempts * 2)) seconds (NTPSynchronized=${state:-unknown}); restore a reachable NTP source and rerun phase 2 before kubeadm bootstrap"
  return 1
}
