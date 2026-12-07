#!/usr/bin/env bash
# User-space runner wrapping neon-sandbox-launcher inside a systemd --user cgroup v2 scope.
# Does not require root or host security changes.
#
# Usage:
#   scripts/neon-sandbox-run.sh [--workdir DIR] [--mem-max 256M] [--cpu-quota 50%] [--tasks-max 64] [--no-cgroup] -- <cmd> [args...]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

LAUNCHER="${NEON_SANDBOX_LAUNCHER:-${ROOT_DIR}/build/neon-sandbox-launcher}"
WORKDIR=""
TMPFS_SIZE="64m"
MEM_MAX="256M"
MEM_HIGH="192M"
CPU_QUOTA="50%"
CPU_WEIGHT="10"
TASKS_MAX="64"
USE_CGROUP="auto"

usage() {
  cat >&2 <<EOF
Usage: $0 [options] -- <cmd> [args...]
Options:
  --launcher PATH     Path to neon-sandbox-launcher (default: \$NEON_SANDBOX_LAUNCHER or build/neon-sandbox-launcher)
  --workdir DIR       Host directory to bind-mount at /workspace
  --tmpfs-size SIZE   Size limit for /tmp tmpfs (default: 64m)
  --mem-max SIZE      Per-sandbox cgroup MemoryMax (default: 256M)
  --mem-high SIZE     Per-sandbox cgroup MemoryHigh (default: 192M)
  --cpu-quota PCT     Per-sandbox cgroup CPUQuota (default: 50%)
  --tasks-max NUM     Per-sandbox cgroup TasksMax (default: 64)
  --require-cgroup    Fail if systemd --user cgroup v2 scope is unavailable
  --no-cgroup         Run launcher directly without systemd-run --user --scope
EOF
  exit 64
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --launcher) LAUNCHER="$2"; shift 2 ;;
    --workdir) WORKDIR="$2"; shift 2 ;;
    --tmpfs-size) TMPFS_SIZE="$2"; shift 2 ;;
    --mem-max) MEM_MAX="$2"; shift 2 ;;
    --mem-high) MEM_HIGH="$2"; shift 2 ;;
    --cpu-quota) CPU_QUOTA="$2"; shift 2 ;;
    --tasks-max) TASKS_MAX="$2"; shift 2 ;;
    --require-cgroup) USE_CGROUP="require"; shift ;;
    --no-cgroup) USE_CGROUP="no"; shift ;;
    -h|--help) usage ;;
    --) shift; break ;;
    *) usage ;;
  esac
done

if [[ $# -lt 1 ]]; then
  usage
fi

if [[ ! -x "${LAUNCHER}" ]]; then
  echo "ERROR: launcher not executable: ${LAUNCHER} (run 'make -C src' first)" >&2
  exit 127
fi

LAUNCHER_ARGS=(--tmpfs-size "${TMPFS_SIZE}")
if [[ -n "${WORKDIR}" ]]; then
  LAUNCHER_ARGS+=(--workdir "${WORKDIR}")
fi
LAUNCHER_ARGS+=(-- "$@")

can_use_systemd_user_scope() {
  command -v systemd-run >/dev/null 2>&1 || return 1
  systemctl --user is-system-running >/dev/null 2>&1 || [[ "$(systemctl --user is-system-running 2>/dev/null || true)" == "degraded" ]] || return 1
  return 0
}

if [[ "${USE_CGROUP}" == "no" ]]; then
  exec "${LAUNCHER}" "${LAUNCHER_ARGS[@]}"
fi

if can_use_systemd_user_scope; then
  exec systemd-run --user --scope --quiet \
    --slice=neon-sandbox.slice \
    -p "MemoryMax=${MEM_MAX}" \
    -p "MemoryHigh=${MEM_HIGH}" \
    -p "MemorySwapMax=0" \
    -p "CPUQuota=${CPU_QUOTA}" \
    -p "CPUWeight=${CPU_WEIGHT}" \
    -p "TasksMax=${TASKS_MAX}" \
    -p "OOMPolicy=kill" \
    -- "${LAUNCHER}" "${LAUNCHER_ARGS[@]}"
else
  if [[ "${USE_CGROUP}" == "require" ]]; then
    echo "ERROR: systemd --user cgroup scope is unavailable in this session" >&2
    exit 78
  fi
  echo "INFO: systemd --user scope unavailable; running launcher directly without cgroup wrapper" >&2
  exec "${LAUNCHER}" "${LAUNCHER_ARGS[@]}"
fi
