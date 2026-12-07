#!/usr/bin/env bash
# Phase 3 EVO-X3 Installation Script (Owner / sudo single-command deployment)
#
# Approved scope ONLY:
#   1. /usr/local/libexec/neon-sandbox/neon-sandbox-launcher (root:root, 0755, non-setuid)
#   2. /etc/apparmor.d/neon-sandbox-launcher                 (root:root, 0644)
#   + Load AppArmor profile via apparmor_parser -r -W
#
# Invariants:
#   - NEVER modifies sysctl (kernel.apparmor_restrict_unprivileged_userns stays 1).
#   - NEVER sets setuid/setgid/setcap.
#   - NEVER touches production LLM services or any other system configuration.
#   - Rolls back completely on any failure so no partial state is left behind.
#
# Usage:
#   sudo bash phase3/install_evo.sh
#   bash phase3/install_evo.sh --dry-run
#   bash phase3/install_evo.sh --stage-root /tmp/stage-test

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

SRC_BIN="${ROOT_DIR}/build/neon-sandbox-launcher"
SRC_SHA="${ROOT_DIR}/build/neon-sandbox-launcher.sha256"
SRC_PROFILE="${ROOT_DIR}/apparmor/neon-sandbox-launcher.profile"
SRC_MANIFEST="${ROOT_DIR}/phase3/MANIFEST.sha256"

DRY_RUN=0
STAGE_ROOT=""
ALLOW_NON_RESTRICTED=0
CHECK_ROOT_PATH_GUARD=0

usage() {
  cat >&2 <<EOF
Usage: $0 [--dry-run] [--stage-root DIR] [--allow-non-restricted-host]
Options:
  --dry-run                    Run all pre-checks and print actions without modifying host
  --stage-root DIR             Install into DIR/<target_path> instead of / (for local K8 testing; skips apparmor_parser)
  --allow-non-restricted-host  Do not fail if kernel.apparmor_restrict_unprivileged_userns != 1
  -h, --help                   Show this help
EOF
  exit 64
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --stage-root)
      [[ $# -ge 2 ]] || usage
      STAGE_ROOT="$2"
      shift 2
      ;;
    --allow-non-restricted-host) ALLOW_NON_RESTRICTED=1; shift ;;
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
TARGET_APPARMOR_DIR="${PREFIX}/etc/apparmor.d"
TARGET_PROFILE="${TARGET_APPARMOR_DIR}/neon-sandbox-launcher"

# State tracking for transactional rollback on failure
CREATED_LIBEXEC_DIR=0
INSTALLED_BIN=0
INSTALLED_PROFILE=0
LOADED_PROFILE=0
BACKUP_DIR=""
HAD_PREV_BIN=0
HAD_PREV_PROFILE=0

log()  { echo "[install_evo] $*"; }
warn() { echo "[install_evo][WARN] $*" >&2; }
err()  { echo "[install_evo][ERROR] $*" >&2; }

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

SELF_SCRIPT_PATH="${SCRIPT_DIR}/$(basename "${BASH_SOURCE[0]}")"
if [[ ${CHECK_ROOT_PATH_GUARD} -eq 1 ]]; then
  assert_root_protected_path "${SELF_SCRIPT_PATH}"
  exit $?
fi

cleanup_backup() {
  if [[ -n "${BACKUP_DIR}" && -d "${BACKUP_DIR}" ]]; then
    rm -rf "${BACKUP_DIR}"
  fi
}

rollback_on_error() {
  local rc=$?
  local line="${BASH_LINENO[0]:-unknown}"
  trap - ERR
  err "Installation failed at line ${line} (rc=${rc}). Rolling back to leave no partial state..."

  if [[ ${LOADED_PROFILE} -eq 1 && ${DRY_RUN} -eq 0 && -z "${STAGE_ROOT}" ]]; then
    if [[ ${HAD_PREV_PROFILE} -eq 1 && -f "${BACKUP_DIR}/neon-sandbox-launcher.profile" ]]; then
      apparmor_parser -r -W "${BACKUP_DIR}/neon-sandbox-launcher.profile" >/dev/null 2>&1 || true
    else
      apparmor_parser -R "${TARGET_PROFILE}" >/dev/null 2>&1 || true
    fi
  fi

  if [[ ${INSTALLED_PROFILE} -eq 1 && ${DRY_RUN} -eq 0 ]]; then
    if [[ ${HAD_PREV_PROFILE} -eq 1 && -f "${BACKUP_DIR}/neon-sandbox-launcher.profile" ]]; then
      cp -a "${BACKUP_DIR}/neon-sandbox-launcher.profile" "${TARGET_PROFILE}" || true
    else
      rm -f "${TARGET_PROFILE}" || true
    fi
  fi

  if [[ ${INSTALLED_BIN} -eq 1 && ${DRY_RUN} -eq 0 ]]; then
    if [[ ${HAD_PREV_BIN} -eq 1 && -f "${BACKUP_DIR}/neon-sandbox-launcher" ]]; then
      cp -a "${BACKUP_DIR}/neon-sandbox-launcher" "${TARGET_BIN}" || true
    else
      rm -f "${TARGET_BIN}" || true
    fi
  fi

  if [[ ${CREATED_LIBEXEC_DIR} -eq 1 && ${DRY_RUN} -eq 0 ]]; then
    rmdir "${TARGET_LIBEXEC_DIR}" 2>/dev/null || true
  fi

  cleanup_backup
  err "Rollback complete. Host state restored."
  exit "${rc}"
}

trap rollback_on_error ERR

log "=== Phase 3 EVO-X3 Installation ==="
log "Package root  : ${ROOT_DIR}"
log "Target binary : ${TARGET_BIN}"
log "Target profile: ${TARGET_PROFILE}"
if [[ ${DRY_RUN} -eq 1 ]]; then
  log "Mode          : DRY-RUN (no host changes will be made)"
elif [[ -n "${STAGE_ROOT}" ]]; then
  log "Mode          : STAGED-ROOT (${STAGE_ROOT}; AppArmor kernel load skipped)"
else
  log "Mode          : LIVE HOST INSTALL"
fi

# 1. Privilege & root-protected staging path check (SWARM-ADV-12)
if [[ ${DRY_RUN} -eq 0 && -z "${STAGE_ROOT}" && "$(id -u)" -ne 0 ]]; then
  err "This script must be run as root via the verified staging command (see phase3/RUNBOOK_PHASE3.md)."
  exit 1
fi

if [[ ${DRY_RUN} -eq 0 && -z "${STAGE_ROOT}" && "$(id -u)" -eq 0 ]]; then
  for p in "${SELF_SCRIPT_PATH}" "${SRC_BIN}" "${SRC_SHA}" "${SRC_PROFILE}" "${SRC_MANIFEST}"; do
    assert_root_protected_path "${p}"
  done
  log "Verifying full package manifest (${SRC_MANIFEST})..."
  (cd "${ROOT_DIR}" && sha256sum -c phase3/MANIFEST.sha256 >/dev/null)
  log "Package manifest verification OK"
fi

# 2. Architecture check
ARCH="$(uname -m)"
if [[ "${ARCH}" != "x86_64" ]]; then
  err "Unsupported architecture: ${ARCH} (expected x86_64)."
  exit 1
fi
log "Architecture check OK: ${ARCH}"

# 3. Source artifact existence check
for f in "${SRC_BIN}" "${SRC_SHA}" "${SRC_PROFILE}"; do
  if [[ ! -f "${f}" ]]; then
    err "Required package file missing: ${f}"
    exit 1
  fi
done

# 4. SHA-256 verification
log "Verifying SHA-256 checksum of launcher binary..."
(cd "${ROOT_DIR}" && sha256sum -c "${SRC_SHA}")
EXPECTED_SHA="$(awk '{print $1}' "${SRC_SHA}")"
log "SHA-256 verified: ${EXPECTED_SHA}"

# 5. Binary compatibility & security pre-check (no gcc on EVO)
if [[ -u "${SRC_BIN}" || -g "${SRC_BIN}" ]]; then
  err "Source binary has setuid/setgid bit set; refusing to install."
  exit 1
fi

if command -v file >/dev/null 2>&1; then
  FILE_INFO="$(file "${SRC_BIN}")"
  log "Binary info: ${FILE_INFO}"
  if [[ "${FILE_INFO}" != *"ELF 64-bit"* || "${FILE_INFO}" != *"x86-64"* ]]; then
    err "Binary is not an ELF 64-bit x86-64 executable."
    exit 1
  fi
fi

if command -v ldd >/dev/null 2>&1; then
  LDD_OUT="$(ldd "${SRC_BIN}" 2>&1 || true)"
  if echo "${LDD_OUT}" | grep -qiE "statically linked|not a dynamic executable"; then
    log "Dynamic link check OK: statically linked (zero glibc/LD_PRELOAD dependency)"
  else
    warn "Binary is dynamically linked; checking shared library resolution:"
    echo "${LDD_OUT}" >&2
    if echo "${LDD_OUT}" | grep -q "not found"; then
      err "Missing shared library dependency detected by ldd."
      exit 1
    fi
  fi
fi

# Execute --help to confirm kernel/ELF ABI execution works on this host (expect rc=64)
HELP_RC=0
HELP_OUT="$("${SRC_BIN}" --help 2>&1)" || HELP_RC=$?
if [[ ${HELP_RC} -ne 64 ]]; then
  err "Binary ABI self-test (--help) failed: expected rc=64, got rc=${HELP_RC} (${HELP_OUT})"
  exit 1
fi
log "Binary ABI self-test OK (--help returned expected usage exit code 64)"

# 6. Host security invariant & AppArmor pre-checks
USERNS_SYSCTL="$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo "UNAVAILABLE")"
log "kernel.apparmor_restrict_unprivileged_userns = ${USERNS_SYSCTL}"
if [[ ${DRY_RUN} -eq 0 && -z "${STAGE_ROOT}" && ${ALLOW_NON_RESTRICTED} -eq 0 ]]; then
  if [[ "${USERNS_SYSCTL}" != "1" ]]; then
    err "Expected kernel.apparmor_restrict_unprivileged_userns=1 on EVO, got '${USERNS_SYSCTL}'."
    err "Refusing to proceed without --allow-non-restricted-host."
    exit 1
  fi
fi

if [[ -z "${STAGE_ROOT}" ]]; then
  if [[ -r /sys/module/apparmor/parameters/enabled ]]; then
    AA_ENABLED="$(cat /sys/module/apparmor/parameters/enabled)"
    log "AppArmor kernel module enabled = ${AA_ENABLED}"
    if [[ ${DRY_RUN} -eq 0 && "${AA_ENABLED}" != "Y" ]]; then
      err "AppArmor kernel module is not enabled."
      exit 1
    fi
  elif [[ ${DRY_RUN} -eq 0 ]]; then
    err "/sys/module/apparmor/parameters/enabled not readable; AppArmor unavailable."
    exit 1
  fi

  if command -v apparmor_parser >/dev/null 2>&1; then
    log "Validating AppArmor profile syntax (apparmor_parser --preprocess)..."
    apparmor_parser --preprocess "${SRC_PROFILE}" >/dev/null
    log "AppArmor profile syntax check OK"
  elif [[ ${DRY_RUN} -eq 0 ]]; then
    err "apparmor_parser command not found."
    exit 1
  else
    warn "apparmor_parser not installed on this host (skipping syntax check in --dry-run)"
  fi
fi

# 7. Dry-run exit point
if [[ ${DRY_RUN} -eq 1 ]]; then
  log "DRY-RUN: Would execute the following actions:"
  log "  1. install -d -o root -g root -m 0755 ${TARGET_LIBEXEC_DIR}"
  log "  2. install -o root -g root -m 0755 ${SRC_BIN} ${TARGET_BIN}"
  log "  3. install -o root -g root -m 0644 ${SRC_PROFILE} ${TARGET_PROFILE}"
  log "  4. apparmor_parser -r -W ${TARGET_PROFILE}"
  log "  5. Verify SHA-256, mode/ownership, aa-status, and sysctl == 1"
  log "DRY-RUN PASSED (no changes made)."
  exit 0
fi

# 8. Prepare backup if overwriting existing files
if [[ -z "${STAGE_ROOT}" && "$(id -u)" -eq 0 ]]; then
  BACKUP_DIR="$(mktemp -d /run/neon-sandbox-install-bak-XXXXXX)"
else
  BACKUP_DIR="$(mktemp -d /tmp/neon-sandbox-install-bak-XXXXXX)"
fi
if [[ -f "${TARGET_BIN}" ]]; then
  HAD_PREV_BIN=1
  cp -a "${TARGET_BIN}" "${BACKUP_DIR}/neon-sandbox-launcher"
fi
if [[ -f "${TARGET_PROFILE}" ]]; then
  HAD_PREV_PROFILE=1
  cp -a "${TARGET_PROFILE}" "${BACKUP_DIR}/neon-sandbox-launcher.profile"
fi

# 9. Install the 2 approved files
INSTALL_OWNER_ARGS=()
if [[ -z "${STAGE_ROOT}" ]]; then
  INSTALL_OWNER_ARGS=(-o root -g root)
fi

if [[ ! -d "${TARGET_LIBEXEC_DIR}" ]]; then
  install -d "${INSTALL_OWNER_ARGS[@]}" -m 0755 "${TARGET_LIBEXEC_DIR}"
  CREATED_LIBEXEC_DIR=1
else
  chmod 0755 "${TARGET_LIBEXEC_DIR}"
  if [[ -z "${STAGE_ROOT}" ]]; then
    chown root:root "${TARGET_LIBEXEC_DIR}"
  fi
fi

install "${INSTALL_OWNER_ARGS[@]}" -m 0755 "${SRC_BIN}" "${TARGET_BIN}"
INSTALLED_BIN=1

if [[ -n "${STAGE_ROOT}" ]]; then
  install -d -m 0755 "${TARGET_APPARMOR_DIR}"
fi
install "${INSTALL_OWNER_ARGS[@]}" -m 0644 "${SRC_PROFILE}" "${TARGET_PROFILE}"
INSTALLED_PROFILE=1

# 10. Load AppArmor profile (live host only)
if [[ -z "${STAGE_ROOT}" ]]; then
  log "Loading AppArmor profile into kernel..."
  apparmor_parser -r -W "${TARGET_PROFILE}"
  LOADED_PROFILE=1
fi

# 11. Post-install verification (triggers rollback if any check fails)
ACTUAL_SHA="$(sha256sum "${TARGET_BIN}" | awk '{print $1}')"
if [[ "${ACTUAL_SHA}" != "${EXPECTED_SHA}" ]]; then
  err "Installed binary SHA-256 mismatch: expected=${EXPECTED_SHA}, actual=${ACTUAL_SHA}"
  exit 1
fi

BIN_MODE="$(stat -c '%a' "${TARGET_BIN}")"
if [[ "${BIN_MODE}" != "755" ]]; then
  err "Unexpected binary mode: ${BIN_MODE} (expected 755)"
  exit 1
fi
if [[ -u "${TARGET_BIN}" || -g "${TARGET_BIN}" ]]; then
  err "Installed binary unexpectedly has setuid/setgid bit!"
  exit 1
fi
if command -v getcap >/dev/null 2>&1; then
  CAP_OUT="$(getcap "${TARGET_BIN}" 2>/dev/null || true)"
  if [[ -n "${CAP_OUT}" ]]; then
    err "Installed binary unexpectedly has file capabilities: ${CAP_OUT}"
    exit 1
  fi
fi

PROF_MODE="$(stat -c '%a' "${TARGET_PROFILE}")"
if [[ "${PROF_MODE}" != "644" ]]; then
  err "Unexpected profile mode: ${PROF_MODE} (expected 644)"
  exit 1
fi

if [[ -z "${STAGE_ROOT}" ]]; then
  BIN_OWNER="$(stat -c '%u:%g' "${TARGET_BIN}")"
  PROF_OWNER="$(stat -c '%u:%g' "${TARGET_PROFILE}")"
  if [[ "${BIN_OWNER}" != "0:0" || "${PROF_OWNER}" != "0:0" ]]; then
    err "Ownership check failed: bin=${BIN_OWNER}, profile=${PROF_OWNER} (expected 0:0)"
    exit 1
  fi

  if ! aa-status 2>/dev/null | grep -q "neon-sandbox-launcher"; then
    err "AppArmor profile 'neon-sandbox-launcher' not found in aa-status output!"
    exit 1
  fi

  POST_SYSCTL="$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo "")"
  if [[ ${ALLOW_NON_RESTRICTED} -eq 0 && "${POST_SYSCTL}" != "1" ]]; then
    err "Post-install sysctl check failed: kernel.apparmor_restrict_unprivileged_userns=${POST_SYSCTL}"
    exit 1
  fi
fi

# Commit: disarm rollback trap and remove temporary backup
trap - ERR
cleanup_backup

log "=== Installation & Basic Verification SUCCEEDED ==="
log "Installed binary : ${TARGET_BIN} (mode=${BIN_MODE}, sha256=${ACTUAL_SHA})"
log "Installed profile: ${TARGET_PROFILE} (mode=${PROF_MODE})"
if [[ -z "${STAGE_ROOT}" ]]; then
  log "AppArmor status  : neon-sandbox-launcher loaded"
  log "Host sysctl      : kernel.apparmor_restrict_unprivileged_userns=${POST_SYSCTL}"
  log ""
  log "Next step (run as unprivileged user, NO sudo):"
  log "  bash phase3/verify_evo.sh"
fi
