#!/usr/bin/env bash
# Phase 3 EVO-X3 Rollback / Unload / Reload Script (Owner / sudo)
#
# Supports three modes for clean rollback and Phase 3 rollback-recovery verification:
#   --remove       (default) Unload AppArmor profile and delete both installed files
#   --unload-only  Unload AppArmor profile only (leaves files on disk to verify fail-closed rc=77)
#   --reload       Reload AppArmor profile from /etc/apparmor.d/neon-sandbox-launcher
#
# Invariants:
#   - NEVER modifies sysctl (kernel.apparmor_restrict_unprivileged_userns stays 1).
#   - NEVER touches production LLM services or other AppArmor profiles.
#
# Usage:
#   sudo bash phase3/rollback_evo.sh --unload-only
#   sudo bash phase3/rollback_evo.sh --reload
#   sudo bash phase3/rollback_evo.sh --remove
#   bash phase3/rollback_evo.sh --dry-run --remove

set -euo pipefail

MODE="remove"
DRY_RUN=0
STAGE_ROOT=""
CHECK_ROOT_PATH_GUARD=0

usage() {
  cat >&2 <<EOF
Usage: $0 [--remove | --unload-only | --reload] [--dry-run] [--stage-root DIR]
Options:
  --remove           Unload profile and remove installed binary + profile (default)
  --unload-only      Unload AppArmor profile only (for verifying fail-closed exit code 77)
  --reload           Reload AppArmor profile from /etc/apparmor.d/neon-sandbox-launcher
  --dry-run          Print actions without modifying host
  --stage-root DIR   Operate under DIR/<target_path> instead of / (for local K8 testing)
  -h, --help         Show this help
EOF
  exit 64
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --remove) MODE="remove"; shift ;;
    --unload-only) MODE="unload-only"; shift ;;
    --reload) MODE="reload"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --stage-root)
      [[ $# -ge 2 ]] || usage
      STAGE_ROOT="$2"
      shift 2
      ;;
    --check-root-path-guard) CHECK_ROOT_PATH_GUARD=1; shift ;;
    -h|--help) usage ;;
    *) usage ;;
  esac
done

PREFIX=""
if [[ -n "${STAGE_ROOT}" ]]; then
  PREFIX="${STAGE_ROOT%/}"
fi

TARGET_LIBEXEC_DIR="${PREFIX}/usr/local/libexec/neon-sandbox"
TARGET_BIN="${TARGET_LIBEXEC_DIR}/neon-sandbox-launcher"
TARGET_PROFILE="${PREFIX}/etc/apparmor.d/neon-sandbox-launcher"

log() { echo "[rollback_evo] $*"; }
err() { echo "[rollback_evo][ERROR] $*" >&2; }

assert_root_protected_path() {
  local target="$1"
  local cur="$target"
  if [[ "${cur}" != /* || ! -e "${cur}" ]]; then
    err "Protected path invalid or missing: ${cur}"
    return 1
  fi
  while true; do
    if [[ -L "${cur}" ]]; then
      err "Refusing symlink in protected path hierarchy: ${cur}"
      return 1
    fi
    local uid mode_oct
    uid="$(stat -c '%u' "${cur}")"
    mode_oct="$(stat -c '%a' "${cur}")"
    if [[ "${uid}" -ne 0 ]]; then
      err "Unsafe path '${cur}': owned by uid=${uid} (expected root uid=0). Run via verified stage_and_run.sh."
      return 1
    fi
    if (( (8#${mode_oct} & 8#0022) != 0 )); then
      err "Unsafe path '${cur}': mode=${mode_oct} is group/other writable. Run via verified stage_and_run.sh."
      return 1
    fi
    [[ "${cur}" == "/" ]] && break
    cur="$(dirname "${cur}")"
  done
  return 0
}

SELF_SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
if [[ ${CHECK_ROOT_PATH_GUARD} -eq 1 ]]; then
  assert_root_protected_path "${SELF_SCRIPT_PATH}"
  exit $?
fi

if [[ ${DRY_RUN} -eq 0 && -z "${STAGE_ROOT}" && "$(id -u)" -ne 0 ]]; then
  err "This script must be run as root via the verified staging command (see phase3/RUNBOOK_PHASE3.md)."
  exit 1
fi

if [[ ${DRY_RUN} -eq 0 && -z "${STAGE_ROOT}" && "$(id -u)" -eq 0 ]]; then
  assert_root_protected_path "${SELF_SCRIPT_PATH}"
fi

log "=== Phase 3 EVO-X3 Rollback / Profile Control (mode=${MODE}) ==="

case "${MODE}" in
  unload-only)
    if [[ ${DRY_RUN} -eq 1 ]]; then
      log "DRY-RUN: Would run: apparmor_parser -R ${TARGET_PROFILE}"
      exit 0
    fi
    if [[ -z "${STAGE_ROOT}" ]]; then
      if [[ -f "${TARGET_PROFILE}" ]]; then
        apparmor_parser -R "${TARGET_PROFILE}" || true
      else
        err "Profile file not found: ${TARGET_PROFILE}"
        exit 1
      fi
      if aa-status 2>/dev/null | grep -q "neon-sandbox-launcher"; then
        err "Profile 'neon-sandbox-launcher' still appears in aa-status!"
        exit 1
      fi
      log "Profile unloaded cleanly. Binary remains at ${TARGET_BIN}."
      log "Next (as unprivileged user): bash phase3/verify_evo.sh --mode post-unload"
    else
      log "STAGED-ROOT: AppArmor kernel unload skipped (no kernel state in stage-root)."
    fi
    ;;

  reload)
    if [[ ${DRY_RUN} -eq 1 ]]; then
      log "DRY-RUN: Would run: apparmor_parser -r -W ${TARGET_PROFILE}"
      exit 0
    fi
    if [[ ! -f "${TARGET_PROFILE}" ]]; then
      err "Cannot reload: profile file missing: ${TARGET_PROFILE}"
      exit 1
    fi
    if [[ -z "${STAGE_ROOT}" ]]; then
      apparmor_parser -r -W "${TARGET_PROFILE}"
      if ! aa-status 2>/dev/null | grep -q "neon-sandbox-launcher"; then
        err "Profile 'neon-sandbox-launcher' not found in aa-status after reload!"
        exit 1
      fi
      log "Profile reloaded cleanly."
      log "Next (as unprivileged user): bash phase3/verify_evo.sh --mode post-reload"
    else
      log "STAGED-ROOT: AppArmor kernel reload skipped."
    fi
    ;;

  remove)
    if [[ ${DRY_RUN} -eq 1 ]]; then
      log "DRY-RUN: Would unload ${TARGET_PROFILE}, remove ${TARGET_PROFILE}, remove ${TARGET_LIBEXEC_DIR}"
      exit 0
    fi
    if [[ -z "${STAGE_ROOT}" && -f "${TARGET_PROFILE}" ]]; then
      apparmor_parser -R "${TARGET_PROFILE}" >/dev/null 2>&1 || true
    fi
    rm -f "${TARGET_PROFILE}"
    rm -f "${TARGET_BIN}"
    rmdir "${TARGET_LIBEXEC_DIR}" 2>/dev/null || true

    if [[ -e "${TARGET_PROFILE}" || -e "${TARGET_BIN}" ]]; then
      err "Failed to remove all installed files."
      exit 1
    fi

    if [[ -z "${STAGE_ROOT}" ]]; then
      if aa-status 2>/dev/null | grep -q "neon-sandbox-launcher"; then
        err "Profile 'neon-sandbox-launcher' still appears in aa-status after removal!"
        exit 1
      fi
      POST_SYSCTL="$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo "UNAVAILABLE")"
      log "Host sysctl kernel.apparmor_restrict_unprivileged_userns = ${POST_SYSCTL}"
    fi
    log "CLEAN: Profile unloaded and all installed files removed."
    ;;
esac
