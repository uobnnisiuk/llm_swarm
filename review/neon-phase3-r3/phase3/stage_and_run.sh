#!/usr/bin/env bash
# Phase 3 EVO-X3 Verified Staging & Execution Bootstrapper (SWARM-ADV-12 mitigation)
#
# Security model:
#   1. Owner's single sudo command copies ONLY this script into a root-owned,
#      non-user-writable directory under /run (mode 0700), verifies THIS script's
#      SHA-256 against the reviewed hash, and executes it from there.
#   2. This script verifies that --stage-dir and every ancestor up to / are
#      owned by root (uid 0) and not group/world-writable (no g+w / o+w).
#   3. Copies phase3/MANIFEST.sha256 into --stage-dir and verifies its SHA-256
#      against EXPECTED_MANIFEST_SHA256 pinned inside this already-verified script.
#   4. Copies every regular file listed in MANIFEST.sha256 into --stage-dir
#      (rejecting symlinks and path traversal), then runs `sha256sum -c` inside
#      --stage-dir before any staged script or binary is executed.
#   5. Only AFTER all hashes match, opens --stage-dir to 0755 (still root:root,
#      unwritable by non-root) so verify_evo.sh can run unprivileged from the
#      verified staging tree, then runs the requested Phase 3 script from --stage-dir.
#   6. Outer trap removes --stage-dir on exit, leaving zero extra files on EVO.

set -euo pipefail

# Pinned SHA-256 of phase3/MANIFEST.sha256 (updated whenever any Phase 3 artifact changes)
EXPECTED_MANIFEST_SHA256="c2aec2d245265c92653c4234f1a69acde880130c2ee5eb3905d94cac97c85d37"

SRC_DIR=""
STAGE_DIR=""
TARGET_SCRIPT="run_phase3_evo.sh"
TEST_NONROOT=0
EXTRA_ARGS=()

err() { echo "[stage_and_run][ERROR] $*" >&2; }
log() { echo "[stage_and_run] $*"; }

usage() {
  cat >&2 <<EOF
Usage: $0 --src DIR --stage-dir DIR [--target run_phase3_evo.sh|install_evo.sh|rollback_evo.sh] [--test-nonroot] [-- <target args...>]
EOF
  exit 64
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --src)
      [[ $# -ge 2 ]] || usage
      SRC_DIR="$2"
      shift 2
      ;;
    --stage-dir)
      [[ $# -ge 2 ]] || usage
      STAGE_DIR="$2"
      shift 2
      ;;
    --target)
      [[ $# -ge 2 ]] || usage
      TARGET_SCRIPT="$2"
      shift 2
      ;;
    --test-nonroot)
      TEST_NONROOT=1
      shift
      ;;
    --)
      shift
      EXTRA_ARGS+=("$@")
      break
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

if [[ -z "${SRC_DIR}" || -z "${STAGE_DIR}" ]]; then
  usage
fi

case "${TARGET_SCRIPT}" in
  run_phase3_evo.sh|install_evo.sh|rollback_evo.sh) ;;
  *)
    err "Refusing disallowed --target '${TARGET_SCRIPT}'."
    exit 64
    ;;
esac

if [[ ${TEST_NONROOT} -eq 1 && "$(id -u)" -eq 0 ]]; then
  err "--test-nonroot is only allowed for non-root local testing."
  exit 1
fi

if [[ ${TEST_NONROOT} -eq 0 && "$(id -u)" -ne 0 ]]; then
  err "Live staging must be run as root."
  exit 1
fi

if [[ ! "${EXPECTED_MANIFEST_SHA256}" =~ ^[0-9a-f]{64}$ ]]; then
  err "EXPECTED_MANIFEST_SHA256 is not a valid 64-hex SHA-256 digest."
  exit 1
fi

assert_root_protected_path() {
  local target="$1"
  local cur="$target"

  if [[ "${cur}" != /* ]]; then
    err "Protected path must be absolute: ${cur}"
    return 1
  fi
  if [[ ! -e "${cur}" ]]; then
    err "Protected path does not exist: ${cur}"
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
      err "Path '${cur}' is owned by uid=${uid} (must be root uid=0)."
      return 1
    fi
    if (( (8#${mode_oct} & 8#0022) != 0 )); then
      err "Path '${cur}' has unsafe write permissions mode=${mode_oct} (group/other writable)."
      return 1
    fi
    if [[ "${cur}" == "/" ]]; then
      break
    fi
    cur="$(dirname "${cur}")"
  done
  return 0
}

STAGE_DIR="${STAGE_DIR%/}"
SRC_DIR="${SRC_DIR%/}"

if [[ ! -d "${SRC_DIR}" ]]; then
  err "Source directory does not exist: ${SRC_DIR}"
  exit 1
fi
if [[ ! -d "${STAGE_DIR}" ]]; then
  err "Stage directory does not exist: ${STAGE_DIR}"
  exit 1
fi

SELF_PATH="${BASH_SOURCE[0]}"
if [[ "${SELF_PATH}" != /* ]]; then
  SELF_PATH="$(cd "$(dirname "${SELF_PATH}")" && pwd)/$(basename "${SELF_PATH}")"
fi

if [[ ${TEST_NONROOT} -eq 0 ]]; then
  assert_root_protected_path "${STAGE_DIR}"
  assert_root_protected_path "${SELF_PATH}"
  # Keep staging directory unreadable by non-root until all hashes are verified
  chmod 0700 "${STAGE_DIR}"
fi

INSTALL_OWNER_ARGS=()
if [[ ${TEST_NONROOT} -eq 0 ]]; then
  INSTALL_OWNER_ARGS=(-o root -g root)
fi

# 1. Stage and verify MANIFEST.sha256 against pinned EXPECTED_MANIFEST_SHA256
SRC_MANIFEST="${SRC_DIR}/phase3/MANIFEST.sha256"
if [[ -L "${SRC_MANIFEST}" || ! -f "${SRC_MANIFEST}" ]]; then
  err "Manifest missing or not a regular file: ${SRC_MANIFEST}"
  exit 1
fi

install -d "${INSTALL_OWNER_ARGS[@]}" -m 0755 "${STAGE_DIR}/phase3"
install "${INSTALL_OWNER_ARGS[@]}" -m 0644 "${SRC_MANIFEST}" "${STAGE_DIR}/phase3/MANIFEST.sha256"

if ! printf '%s  %s\n' "${EXPECTED_MANIFEST_SHA256}" "${STAGE_DIR}/phase3/MANIFEST.sha256" | sha256sum -c - >/dev/null 2>&1; then
  err "MANIFEST.sha256 SHA-256 mismatch! Expected ${EXPECTED_MANIFEST_SHA256}."
  exit 1
fi
log "Verified phase3/MANIFEST.sha256 (${EXPECTED_MANIFEST_SHA256})"

# 2. Stage every file listed in the verified MANIFEST.sha256 (rejecting symlinks & traversal)
STAGED_COUNT=0
while IFS= read -r line; do
  [[ -z "${line}" ]] && continue
  if [[ ! "${line}" =~ ^([0-9a-f]{64})[[:space:]][[:space:]]([A-Za-z0-9._/-]+)$ ]]; then
    err "Malformed line in MANIFEST.sha256: ${line}"
    exit 1
  fi
  rel="${BASH_REMATCH[2]}"
  if [[ "${rel}" == /* || "${rel}" == *".."* ]]; then
    err "Unsafe relative path in MANIFEST.sha256: ${rel}"
    exit 1
  fi

  src_file="${SRC_DIR}/${rel}"
  if [[ -L "${src_file}" || ! -f "${src_file}" ]]; then
    err "Refusing missing or non-regular source file: ${src_file}"
    exit 1
  fi

  dst_file="${STAGE_DIR}/${rel}"
  dst_dir="$(dirname "${dst_file}")"
  install -d "${INSTALL_OWNER_ARGS[@]}" -m 0755 "${dst_dir}"

  mode="0644"
  if [[ -x "${src_file}" ]]; then
    mode="0755"
  fi
  install "${INSTALL_OWNER_ARGS[@]}" -m "${mode}" "${src_file}" "${dst_file}"
  STAGED_COUNT=$((STAGED_COUNT + 1))
done < "${STAGE_DIR}/phase3/MANIFEST.sha256"

if [[ ${STAGED_COUNT} -eq 0 ]]; then
  err "MANIFEST.sha256 contained zero entries."
  exit 1
fi

# 3. Verify zero symlinks and full SHA-256 match inside STAGE_DIR
if [[ -n "$(find "${STAGE_DIR}" -type l)" ]]; then
  err "Unexpected symlink detected inside staging directory."
  exit 1
fi

if ! (cd "${STAGE_DIR}" && sha256sum -c phase3/MANIFEST.sha256); then
  err "Staged file SHA-256 verification FAILED; aborting without executing any staged code."
  exit 1
fi
log "All ${STAGED_COUNT} staged files passed SHA-256 verification inside ${STAGE_DIR}."

# 4. Lock down permissions and execute target script from STAGE_DIR
if [[ ${TEST_NONROOT} -eq 0 ]]; then
  chmod 0755 "${STAGE_DIR}"
else
  # In non-root test mode, make staged files read-only during execution to verify immutability
  chmod -R a-w "${STAGE_DIR}"
  trap 'chmod -R u+w "${STAGE_DIR}" 2>/dev/null || true' EXIT
fi

TARGET_PATH="${STAGE_DIR}/phase3/${TARGET_SCRIPT}"
if [[ ! -f "${TARGET_PATH}" ]]; then
  err "Staged target script not found: ${TARGET_PATH}"
  exit 1
fi

# For run_phase3_evo.sh in live mode, default --save-logs-to to ${SRC_DIR}/results unless overridden
RUN_ARGS=()
if [[ "${TARGET_SCRIPT}" == "run_phase3_evo.sh" && ${TEST_NONROOT} -eq 0 ]]; then
  HAS_LOG_OPT=0
  for a in ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}; do
    if [[ "${a}" == "--log-dir" || "${a}" == "--save-logs-to" ]]; then
      HAS_LOG_OPT=1
      break
    fi
  done
  if [[ ${HAS_LOG_OPT} -eq 0 ]]; then
    RUN_ARGS+=(--save-logs-to "${SRC_DIR}/results")
  fi
fi

log "Executing verified script: ${TARGET_PATH}"
set +e
bash "${TARGET_PATH}" ${RUN_ARGS[@]+"${RUN_ARGS[@]}"} ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
RC=$?
set -e
exit "${RC}"
