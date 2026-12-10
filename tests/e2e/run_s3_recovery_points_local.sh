#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Run the RustFS S3 adapter smoke suite against disposable local Docker resources.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly TMP_BASE="$(cd "${TMPDIR:-/tmp}" && pwd -P)"
run_id="$(python3 -c 'import secrets; print(secrets.token_hex(6))')"
readonly NETWORK="atlas-kubekit-s3-live-${run_id}"
readonly CONTAINER="${NETWORK}-rustfs"
readonly VOLUME="${NETWORK}-data"
work_dir=""
network_created=0
container_created=0
volume_created=0

fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }

cleanup() {
  local status=$? cleanup_failed=0
  trap - EXIT
  set +e
  if [ "$container_created" -eq 1 ]; then
    docker rm --force "$CONTAINER" >/dev/null 2>&1 || cleanup_failed=1
    docker container inspect "$CONTAINER" >/dev/null 2>&1 && cleanup_failed=1
  fi
  if [ "$network_created" -eq 1 ]; then
    docker network rm "$NETWORK" >/dev/null 2>&1 || cleanup_failed=1
    docker network inspect "$NETWORK" >/dev/null 2>&1 && cleanup_failed=1
  fi
  if [ "$volume_created" -eq 1 ]; then
    docker volume rm "$VOLUME" >/dev/null 2>&1 || cleanup_failed=1
    docker volume inspect "$VOLUME" >/dev/null 2>&1 && cleanup_failed=1
  fi
  if [ -n "$work_dir" ]; then
    if [[ "$work_dir" == "$TMP_BASE"/atlas-kubekit-s3-local.* ]]; then
      rm -rf -- "$work_dir" && [ ! -e "$work_dir" ] || cleanup_failed=1
    else
      cleanup_failed=1
    fi
  fi
  if [ "$cleanup_failed" -eq 1 ]; then
    printf '[FAIL] Could not verify cleanup of isolated local S3 smoke resources.\n' >&2
    [ "$status" -ne 0 ] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT

cd "$REPO_ROOT"
command -v docker >/dev/null 2>&1 || fail "docker is required"
command -v curl >/dev/null 2>&1 || fail "curl is required"
docker info >/dev/null || fail "Docker daemon is unavailable"
docker image inspect rustfs/rustfs:1.0.0 >/dev/null 2>&1 \
  || fail "cached rustfs/rustfs:1.0.0 image is required"

work_dir="$(mktemp -d "$TMP_BASE/atlas-kubekit-s3-local.XXXXXX")"
chmod 0700 "$work_dir"
env_file="$work_dir/rustfs.env"
port_file="$work_dir/host-port"
access_key="$(python3 -c 'import secrets; print(secrets.token_hex(16).upper())')"
secret_key="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
umask 077
cat > "$env_file" <<EOF
RUSTFS_ACCESS_KEY=$access_key
RUSTFS_SECRET_KEY=$secret_key
RUSTFS_VOLUMES=/data
RUSTFS_ADDRESS=0.0.0.0:9000
RUSTFS_CONSOLE_ADDRESS=127.0.0.1:9001
RUSTFS_CONSOLE_ENABLE=false
RUSTFS_OBS_LOGGER_LEVEL=error
EOF
chmod 0600 "$env_file"

docker network create --label atlas-kubekit.owner=s3-recovery-points-smoke "$NETWORK" >/dev/null
network_created=1
docker volume create --label atlas-kubekit.owner=s3-recovery-points-smoke "$VOLUME" >/dev/null
volume_created=1
docker run --detach --name "$CONTAINER" \
  --label atlas-kubekit.owner=s3-recovery-points-smoke \
  --label "atlas-kubekit.run=$NETWORK" \
  --network "$NETWORK" --publish 127.0.0.1::9000/tcp \
  --env-file "$env_file" --mount "type=volume,src=$VOLUME,dst=/data" \
  rustfs/rustfs:1.0.0 >/dev/null
container_created=1
host_port="$(docker port "$CONTAINER" 9000/tcp | awk -F: 'END {print $NF}')"
[[ "$host_port" =~ ^[0-9]+$ ]] || fail "RustFS did not publish a loopback host port"
printf '%s\n' "$host_port" > "$port_file"

ready=0
for _ in $(seq 1 30); do
  if curl --fail --silent --show-error --max-time 2 \
    "http://127.0.0.1:${host_port}/health/ready" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
[ "$ready" -eq 1 ] || fail "isolated RustFS did not become ready"

export ATLAS_S3_ENDPOINT="http://127.0.0.1:${host_port}"
export ATLAS_S3_INSECURE_LAB_HTTP=1
export ATLAS_S3_TARGET_ID="local-e0-rustfs"
export ATLAS_S3_ACCESS_KEY="$access_key"
export ATLAS_S3_SECRET_KEY="$secret_key"
TMPDIR="$REPO_ROOT/tests" PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}" \
  python3 tests/e2e/s3_recovery_points_smoke.py
