#!/usr/bin/env bash
# Phase 3 EVO-X3 Single-Sudo End-to-End Orchestration Script
#
# Runs the complete Phase 3 deployment, verification, rollback/recovery drill,
# and final re-deployment in ONE owner sudo invocation:
#
#   Stage 01 [root]         : install_evo.sh                        (initial install)
#   Stage 02 [unprivileged] : verify_evo.sh --mode full             (initial verification)
#   Stage 03 [root]         : rollback_evo.sh --unload-only         (profile unload)
#   Stage 04 [unprivileged] : verify_evo.sh --mode post-unload      (fail-closed rc=77 check)
#   Stage 05 [root]         : rollback_evo.sh --reload              (profile reload)
#   Stage 06 [unprivileged] : verify_evo.sh --mode post-reload      (post-reload recovery check)
#   Stage 07 [root]         : rollback_evo.sh --remove              (full removal)
#   Stage 08 [unprivileged] : verify_evo.sh --mode post-remove      (clean pre-install state check)
#   Stage 09 [root]         : install_evo.sh                        (final re-install)
#   Stage 10 [unprivileged] : verify_evo.sh --mode full             (final full verification)
#
# Semantics:
#   - Calls existing phase3/install_evo.sh, phase3/rollback_evo.sh, and phase3/verify_evo.sh
#     without altering their individual contracts.
#   - Records per-stage logs and a machine-readable summary under results/phase3_evo_run_<ts>/.
#   - On any stage failure, stops immediately in a clearly reported safe state:
#       --on-failure rollback (default): rolls back via rollback_evo.sh --remove -> ROLLED_BACK
#       --on-failure keep              : preserves current state and explicitly reports
#                                        INSTALLED_UNVERIFIED / PARTIAL_KEPT
#
# Usage:
#   sudo bash phase3/run_phase3_evo.sh
#   sudo bash phase3/run_phase3_evo.sh --verify-user <unprivileged_user>
#   sudo bash phase3/run_phase3_evo.sh --on-failure keep
#   bash phase3/run_phase3_evo.sh --dry-run

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

INSTALL_SCRIPT="${SCRIPT_DIR}/install_evo.sh"
ROLLBACK_SCRIPT="${SCRIPT_DIR}/rollback_evo.sh"
VERIFY_SCRIPT="${SCRIPT_DIR}/verify_evo.sh"
MANIFEST_FILE="${SCRIPT_DIR}/MANIFEST.sha256"

TARGET_BIN="/usr/local/libexec/neon-sandbox/neon-sandbox-launcher"
TARGET_PROFILE="/etc/apparmor.d/neon-sandbox-launcher"

DRY_RUN=0
ON_FAILURE="rollback"
VERIFY_USER="${SUDO_USER:-}"
LOG_DIR=""
SAVE_LOGS_TO=""
V07_TIMEOUT=""
DEFER_V07=0
V07_DEFER_REASON="本番保護機構との相互作用（cgroup OOM のカーネルログ監視による本番 LLM 停止リスク、2026-12-07 判断）により延期；保守窓等の安全な計画で別途実施必須"
SKIP_LLM_PORTS=0
ALLOW_NON_RESTRICTED=0
CHECK_ROOT_PATH_GUARD=0

usage() {
  cat >&2 <<EOF
Usage: $0 [options]
Options:
  --verify-user USER       Unprivileged user to run verify_evo.sh (default: \$SUDO_USER)
  --on-failure MODE        rollback (default) | keep
                             rollback : automatically run rollback_evo.sh --remove on failure
                             keep     : stop without removing files and report INSTALLED_UNVERIFIED
  --log-dir DIR            Directory for per-stage logs and summary (default: results/phase3_evo_run_<ts>)
  --v07-timeout SECS       Pass --v07-timeout SECS to verify_evo.sh
  --defer-v07              Pass --defer-v07 to full-mode verify_evo.sh stages (02 and 10)
  --dry-run                Validate scripts and print all 10 stages without modifying the host (no sudo needed)
  --skip-llm-ports         Pass --skip-llm-ports to verify_evo.sh (non-EVO testing only)
  --allow-non-restricted   Pass --allow-non-restricted to verify_evo.sh and --allow-non-restricted-host to install_evo.sh (non-EVO testing only)
  -h, --help               Show this help
EOF
  exit 64
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-user)
      [[ $# -ge 2 ]] || usage
      VERIFY_USER="$2"
      shift 2
      ;;
    --on-failure)
      [[ $# -ge 2 ]] || usage
      ON_FAILURE="$2"
      shift 2
      ;;
    --log-dir)
      [[ $# -ge 2 ]] || usage
      LOG_DIR="$2"
      shift 2
      ;;
    --save-logs-to)
      [[ $# -ge 2 ]] || usage
      SAVE_LOGS_TO="$2"
      shift 2
      ;;
    --v07-timeout)
      [[ $# -ge 2 ]] || usage
      V07_TIMEOUT="$2"
      shift 2
      ;;
    --defer-v07) DEFER_V07=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --skip-llm-ports) SKIP_LLM_PORTS=1; shift ;;
    --allow-non-restricted) ALLOW_NON_RESTRICTED=1; shift ;;
    --check-root-path-guard) CHECK_ROOT_PATH_GUARD=1; shift ;;
    -h|--help) usage ;;
    *) usage ;;
  esac
done

case "${ON_FAILURE}" in
  rollback|keep) ;;
  *)
    echo "[run_phase3_evo][ERROR] Invalid --on-failure value '${ON_FAILURE}' (expected rollback or keep)." >&2
    exit 64
    ;;
esac

assert_root_protected_path() {
  local target="$1"
  local cur="$target"
  if [[ "${cur}" != /* || ! -e "${cur}" ]]; then
    echo "[run_phase3_evo][ERROR] Protected path invalid or missing: ${cur}" >&2
    return 1
  fi
  while true; do
    if [[ -L "${cur}" ]]; then
      echo "[run_phase3_evo][ERROR] Refusing symlink in protected path hierarchy: ${cur}" >&2
      return 1
    fi
    local uid mode_oct
    uid="$(stat -c '%u' "${cur}")"
    mode_oct="$(stat -c '%a' "${cur}")"
    if [[ "${uid}" -ne 0 ]]; then
      echo "[run_phase3_evo][ERROR] Unsafe path '${cur}': owned by uid=${uid} (expected root uid=0). Run via verified stage_and_run.sh." >&2
      return 1
    fi
    if (( (8#${mode_oct} & 8#0022) != 0 )); then
      echo "[run_phase3_evo][ERROR] Unsafe path '${cur}': mode=${mode_oct} is group/other writable. Run via verified stage_and_run.sh." >&2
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

for f in "${INSTALL_SCRIPT}" "${ROLLBACK_SCRIPT}" "${VERIFY_SCRIPT}"; do
  if [[ ! -f "${f}" ]]; then
    echo "[run_phase3_evo][ERROR] Required script not found: ${f}" >&2
    exit 1
  fi
done

if [[ ${DRY_RUN} -eq 0 ]]; then
  if [[ "$(id -u)" -ne 0 ]]; then
    echo "[run_phase3_evo][ERROR] Live execution must be run as root via the verified single sudo command (see phase3/RUNBOOK_PHASE3.md)." >&2
    exit 1
  fi

  # SWARM-ADV-12: refuse live root execution from any user-writable path
  for p in "${SELF_SCRIPT_PATH}" "${INSTALL_SCRIPT}" "${ROLLBACK_SCRIPT}" "${VERIFY_SCRIPT}" "${MANIFEST_FILE}"; do
    if ! assert_root_protected_path "${p}"; then
      exit 1
    fi
  done
  if ! (cd "${ROOT_DIR}" && sha256sum -c phase3/MANIFEST.sha256 >/dev/null); then
    echo "[run_phase3_evo][ERROR] MANIFEST.sha256 verification failed inside ${ROOT_DIR}; refusing to proceed." >&2
    exit 1
  fi

  if [[ -z "${VERIFY_USER}" || "${VERIFY_USER}" == "root" ]]; then
    echo "[run_phase3_evo][ERROR] Unprivileged verification user could not be determined (SUDO_USER='${SUDO_USER:-}')." >&2
    echo "  Invoke via 'sudo bash phase3/run_phase3_evo.sh' from a non-root account, or specify '--verify-user <user>'." >&2
    exit 1
  fi

  if ! id "${VERIFY_USER}" >/dev/null 2>&1; then
    echo "[run_phase3_evo][ERROR] Specified --verify-user '${VERIFY_USER}' does not exist." >&2
    exit 1
  fi

  VERIFY_UID="$(id -u "${VERIFY_USER}")"
  VERIFY_GID="$(id -g "${VERIFY_USER}")"
  VERIFY_HOME="$(getent passwd "${VERIFY_USER}" | cut -d: -f6)"
  if [[ "${VERIFY_UID}" -eq 0 ]]; then
    echo "[run_phase3_evo][ERROR] --verify-user '${VERIFY_USER}' has UID 0; verify_evo.sh must run unprivileged." >&2
    exit 1
  fi
else
  if [[ -z "${VERIFY_USER}" ]]; then
    VERIFY_USER="$(id -un)"
  fi
  VERIFY_UID="$(id -u)"
  VERIFY_GID="$(id -g)"
  VERIFY_HOME="${HOME}"
fi

RUN_TS="$(date +%Y%m%d_%H%M%S)"
if [[ -z "${LOG_DIR}" ]]; then
  if [[ ${DRY_RUN} -eq 0 && "$(id -u)" -eq 0 ]]; then
    # Keep live root-written logs inside root-owned staging directory (never write as root into user-owned dirs)
    LOG_DIR="${ROOT_DIR}/.run_logs"
  else
    LOG_DIR="${ROOT_DIR}/results/phase3_evo_run_${RUN_TS}"
  fi
fi
mkdir -p "${LOG_DIR}"
if [[ ${DRY_RUN} -eq 0 && "$(id -u)" -eq 0 ]]; then
  chown 0:0 "${LOG_DIR}"
  chmod 0755 "${LOG_DIR}"
fi

SUMMARY_LOG="${LOG_DIR}/summary.log"
: > "${SUMMARY_LOG}"
exec > >(tee -a "${SUMMARY_LOG}") 2>&1

export_logs_to_user() {
  if [[ -z "${SAVE_LOGS_TO}" || ${DRY_RUN} -eq 1 || "$(id -u)" -ne 0 ]]; then
    return 0
  fi
  local user_dest="${SAVE_LOGS_TO%/}/phase3_evo_run_${RUN_TS}"
  # Flush tee output briefly before archiving
  sleep 0.2
  local detach_prefix=()
  if command -v setsid >/dev/null 2>&1; then
    detach_prefix=(setsid -w)
  fi
  if command -v runuser >/dev/null 2>&1; then
    if tar -C "${LOG_DIR}" -cf - . 2>/dev/null | ${detach_prefix[@]+"${detach_prefix[@]}"} runuser -u "${VERIFY_USER}" -- sh -c 'mkdir -p "$1" && tar -C "$1" -xf -' _ "${user_dest}" 2>/dev/null; then
      echo "[run_phase3_evo] Logs exported (as ${VERIFY_USER}) to: ${user_dest}"
    else
      echo "[run_phase3_evo][WARN] Failed to export logs to ${user_dest} as ${VERIFY_USER}" >&2
    fi
  elif command -v sudo >/dev/null 2>&1; then
    if tar -C "${LOG_DIR}" -cf - . 2>/dev/null | ${detach_prefix[@]+"${detach_prefix[@]}"} sudo -u "${VERIFY_USER}" sh -c 'mkdir -p "$1" && tar -C "$1" -xf -' _ "${user_dest}" 2>/dev/null; then
      echo "[run_phase3_evo] Logs exported (as ${VERIFY_USER}) to: ${user_dest}"
    else
      echo "[run_phase3_evo][WARN] Failed to export logs to ${user_dest} as ${VERIFY_USER}" >&2
    fi
  fi
}

STAGE_RECORDS=()
FINAL_HOST_STATE="UNKNOWN"
INTERRUPTED=0
IN_CLEANUP=0

log()  { echo "[run_phase3_evo] $*"; }
err()  { echo "[run_phase3_evo][ERROR] $*" >&2; }

INSTALL_ARGS=()
if [[ ${ALLOW_NON_RESTRICTED} -eq 1 ]]; then
  INSTALL_ARGS+=(--allow-non-restricted-host)
fi

VERIFY_COMMON_ARGS=()
if [[ ${SKIP_LLM_PORTS} -eq 1 ]]; then
  VERIFY_COMMON_ARGS+=(--skip-llm-ports)
fi
if [[ ${ALLOW_NON_RESTRICTED} -eq 1 ]]; then
  VERIFY_COMMON_ARGS+=(--allow-non-restricted)
fi
if [[ -n "${V07_TIMEOUT}" ]]; then
  VERIFY_COMMON_ARGS+=(--v07-timeout "${V07_TIMEOUT}")
fi

record_stage() {
  local stage_id="$1"
  local status="$2"
  local rc="$3"
  local dur="$4"
  local logfile="$5"
  local desc="$6"
  STAGE_RECORDS+=("${stage_id}|${status}|rc=${rc}|${dur}s|${logfile}|${desc}")
}

print_host_snapshot() {
  local bin_state="absent"
  local prof_state="absent"
  local aa_state="unloaded"
  local sysctl_val="UNAVAILABLE"

  [[ -e "${TARGET_BIN}" ]] && bin_state="present"
  [[ -e "${TARGET_PROFILE}" ]] && prof_state="present"
  if command -v aa-status >/dev/null 2>&1; then
    if aa-status 2>/dev/null | grep -q "neon-sandbox-launcher"; then
      aa_state="loaded"
    fi
  else
    aa_state="aa-status_unavailable"
  fi
  sysctl_val="$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo "UNAVAILABLE")"

  echo "  Target binary   : ${TARGET_BIN} (${bin_state})"
  echo "  Target profile  : ${TARGET_PROFILE} (${prof_state})"
  echo "  AppArmor status : ${aa_state}"
  echo "  Host sysctl     : kernel.apparmor_restrict_unprivileged_userns=${sysctl_val}"
}

print_summary() {
  echo ""
  echo "================================================================="
  echo "=== PHASE 3 ORCHESTRATION SUMMARY ==="
  echo "Mode            : $([[ ${DRY_RUN} -eq 1 ]] && echo "DRY-RUN" || echo "LIVE")"
  echo "Verify user     : ${VERIFY_USER} (uid=${VERIFY_UID})"
  echo "On-failure mode : ${ON_FAILURE}"
  if [[ ${DEFER_V07} -eq 1 ]]; then
    echo "V07 deferral    : ENABLED (--defer-v07: ${V07_DEFER_REASON})"
  else
    echo "V07 deferral    : NONE"
  fi
  echo "Final host state: ${FINAL_HOST_STATE}"
  echo "Summary log     : ${SUMMARY_LOG}"
  echo "--- Stage Results ---"
  local rec
  for rec in ${STAGE_RECORDS[@]+"${STAGE_RECORDS[@]}"}; do
    echo "  ${rec}"
  done
  echo "--- Host State Snapshot ---"
  print_host_snapshot
  echo "================================================================="
}

run_root_stage() {
  local stage_id="$1"
  local desc="$2"
  shift 2
  local stage_log="${LOG_DIR}/${stage_id}.log"
  local t0="${SECONDS}"

  echo ""
  log ">>> [${stage_id}] ${desc}"
  "$@" > "${stage_log}" 2>&1
  local rc=$?
  local dur=$((SECONDS - t0))
  sed 's/^/    /' "${stage_log}"

  if [[ ${rc} -eq 0 ]]; then
    local st="PASS"
    [[ ${DRY_RUN} -eq 1 ]] && st="DRY-RUN-OK"
    record_stage "${stage_id}" "${st}" "${rc}" "${dur}" "${stage_log}" "${desc}"
    log "<<< [${stage_id}] ${st} (${dur}s)"
    return 0
  else
    record_stage "${stage_id}" "FAIL" "${rc}" "${dur}" "${stage_log}" "${desc}"
    err "<<< [${stage_id}] FAILED (rc=${rc}, ${dur}s, log=${stage_log})"
    return "${rc}"
  fi
}

run_verify_stage() {
  local stage_id="$1"
  local desc="$2"
  local mode="$3"
  local stage_log="${LOG_DIR}/${stage_id}.log"
  local t0="${SECONDS}"

  local stage_verify_args=(${VERIFY_COMMON_ARGS[@]+"${VERIFY_COMMON_ARGS[@]}"})
  if [[ "${mode}" == "full" && ${DEFER_V07} -eq 1 ]]; then
    stage_verify_args+=(--defer-v07)
  fi

  echo ""
  log ">>> [${stage_id}] ${desc} (as unprivileged user '${VERIFY_USER}', mode=${mode})"

  if [[ ${DRY_RUN} -eq 1 ]]; then
    local msg="DRY-RUN: Would run as '${VERIFY_USER}': bash ${VERIFY_SCRIPT} ${stage_verify_args[*]:-} --mode ${mode} --log ${stage_log}"
    echo "${msg}" > "${stage_log}"
    echo "    ${msg}"
    record_stage "${stage_id}" "DRY-RUN-OK" "0" "0" "${stage_log}" "${desc}"
    log "<<< [${stage_id}] DRY-RUN-OK (0s)"
    return 0
  fi

  local verify_env=(
    "HOME=${VERIFY_HOME}"
    "USER=${VERIFY_USER}"
    "LOGNAME=${VERIFY_USER}"
  )
  if [[ -d "/run/user/${VERIFY_UID}" ]]; then
    verify_env+=("XDG_RUNTIME_DIR=/run/user/${VERIFY_UID}")
  fi
  if [[ -S "/run/user/${VERIFY_UID}/bus" ]]; then
    verify_env+=("DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${VERIFY_UID}/bus")
  fi

  # SWARM-ADV-16: Detach unprivileged verification stage from root's controlling terminal
  # via setsid -w + </dev/null. If setsid is unavailable, fail-closed unless legacy_tiocsti=0.
  local detach_prefix=()
  if command -v setsid >/dev/null 2>&1; then
    detach_prefix=(setsid -w)
  else
    local tiocsti_val
    tiocsti_val="$(sysctl -n dev.tty.legacy_tiocsti 2>/dev/null || echo "UNAVAILABLE")"
    if [[ "${tiocsti_val}" != "0" ]]; then
      err "setsid is unavailable and dev.tty.legacy_tiocsti='${tiocsti_val}' (expected 0); refusing to run unprivileged verification on root controlling terminal (SWARM-ADV-16)."
      record_stage "${stage_id}" "FAIL" "1" "0" "${stage_log}" "${desc}"
      return 1
    fi
  fi

  local rc=0
  if command -v runuser >/dev/null 2>&1; then
    ${detach_prefix[@]+"${detach_prefix[@]}"} runuser -u "${VERIFY_USER}" -- env "${verify_env[@]}" \
      bash "${VERIFY_SCRIPT}" ${stage_verify_args[@]+"${stage_verify_args[@]}"} --mode "${mode}" --log /dev/null </dev/null 2>&1 | tee "${stage_log}"
    rc=${PIPESTATUS[0]}
  elif command -v sudo >/dev/null 2>&1; then
    ${detach_prefix[@]+"${detach_prefix[@]}"} sudo -u "${VERIFY_USER}" env "${verify_env[@]}" \
      bash "${VERIFY_SCRIPT}" ${stage_verify_args[@]+"${stage_verify_args[@]}"} --mode "${mode}" --log /dev/null </dev/null 2>&1 | tee "${stage_log}"
    rc=${PIPESTATUS[0]}
  else
    err "Neither 'runuser' nor 'sudo' is available to drop privileges to '${VERIFY_USER}'."
    rc=127
  fi

  local dur=$((SECONDS - t0))
  if [[ ${rc} -eq 0 ]]; then
    if [[ "${mode}" == "full" && ${DEFER_V07} -eq 1 ]] || grep -q '^\[DEFERRED\]' "${stage_log}" 2>/dev/null; then
      record_stage "${stage_id}" "PASS_WITH_DEFERRED" "${rc}" "${dur}" "${stage_log}" "${desc}"
      log "<<< [${stage_id}] PASS_WITH_DEFERRED (${dur}s; V07 deferred)"
    else
      record_stage "${stage_id}" "PASS" "${rc}" "${dur}" "${stage_log}" "${desc}"
      log "<<< [${stage_id}] PASS (${dur}s)"
    fi
    return 0
  else
    record_stage "${stage_id}" "FAIL" "${rc}" "${dur}" "${stage_log}" "${desc}"
    err "<<< [${stage_id}] FAILED (rc=${rc}, ${dur}s, log=${stage_log})"
    return "${rc}"
  fi
}

handle_failure() {
  local failed_stage="$1"
  local failed_rc="$2"

  if [[ ${IN_CLEANUP} -eq 1 ]]; then
    return 0
  fi
  IN_CLEANUP=1
  trap '' HUP PIPE

  err "Stopping orchestration at stage '${failed_stage}' (rc=${failed_rc})."

  if [[ ${DRY_RUN} -eq 1 ]]; then
    FINAL_HOST_STATE="DRY_RUN_FAILED (no host changes were made)"
    print_summary
    exit "${failed_rc}"
  fi

  case "${failed_stage}" in
    01_install_initial|09_install_final)
      if [[ ! -e "${TARGET_BIN}" && ! -e "${TARGET_PROFILE}" ]]; then
        FINAL_HOST_STATE="ROLLED_BACK (install_evo.sh auto-rollback left host clean)"
      else
        FINAL_HOST_STATE="ROLLBACK_CHECK_NEEDED (files still present after install_evo.sh failure)"
      fi
      ;;
    07_rollback_remove)
      FINAL_HOST_STATE="REMOVAL_INCOMPLETE (rollback_evo.sh --remove failed; manual inspection required)"
      ;;
    08_verify_post_remove)
      FINAL_HOST_STATE="REMOVED_VERIFY_FAILED (files removed in stage 07; post-remove verification failed)"
      ;;
    *)
      if [[ "${ON_FAILURE}" == "rollback" ]]; then
        log "Running automatic safe rollback (rollback_evo.sh --remove) due to failure at '${failed_stage}'..."
        local rb_log="${LOG_DIR}/99_auto_rollback.log"
        local t0="${SECONDS}"
        bash "${ROLLBACK_SCRIPT}" --remove > "${rb_log}" 2>&1
        local rb_rc=$?
        local rb_dur=$((SECONDS - t0))
        sed 's/^/    /' "${rb_log}"
        if [[ ${rb_rc} -eq 0 ]]; then
          record_stage "99_auto_rollback" "PASS" "${rb_rc}" "${rb_dur}" "${rb_log}" "Automatic safe rollback (--remove)"
          FINAL_HOST_STATE="ROLLED_BACK (自動切り戻し済み・未導入状態)"
        else
          record_stage "99_auto_rollback" "FAIL" "${rb_rc}" "${rb_dur}" "${rb_log}" "Automatic safe rollback (--remove)"
          FINAL_HOST_STATE="ROLLBACK_FAILED (自動切り戻し失敗・手動確認が必要)"
        fi
      else
        case "${failed_stage}" in
          02_verify_initial|06_verify_post_reload|10_verify_final)
            FINAL_HOST_STATE="INSTALLED_UNVERIFIED (導入済み・検証未完了 — 切り戻す場合は sudo bash phase3/rollback_evo.sh --remove)"
            ;;
          *)
            FINAL_HOST_STATE="PARTIAL_KEPT (中間状態で停止 [--on-failure keep] — 切り戻す場合は sudo bash phase3/rollback_evo.sh --remove)"
            ;;
        esac
      fi
      ;;
  esac

  print_summary
  export_logs_to_user
  exit "${failed_rc}"
}

on_signal() {
  local sig="$1"
  local sig_rc=130
  case "${sig}" in
    HUP)  sig_rc=129 ;;
    INT)  sig_rc=130 ;;
    TERM) sig_rc=143 ;;
  esac
  INTERRUPTED=1
  trap '' HUP PIPE
  # On SIGHUP the controlling terminal / tee pipe may be closed; write directly to SUMMARY_LOG
  if [[ "${sig}" == "HUP" ]]; then
    exec >> "${SUMMARY_LOG}" 2>&1
  fi
  err "Received signal ${sig}; stopping safely..."
  handle_failure "SIGNAL_${sig}" "${sig_rc}"
}

trap 'on_signal HUP' HUP
trap 'on_signal INT' INT
trap 'on_signal TERM' TERM

echo "================================================================="
echo "Phase 3 EVO-X3 Single-Sudo End-to-End Orchestration"
echo "Timestamp       : $(date -Iseconds)"
echo "Host            : $(hostname) | $(uname -srm)"
echo "Mode            : $([[ ${DRY_RUN} -eq 1 ]] && echo "DRY-RUN" || echo "LIVE")"
echo "Verify user     : ${VERIFY_USER} (uid=${VERIFY_UID})"
echo "On-failure mode : ${ON_FAILURE}"
if [[ ${DEFER_V07} -eq 1 ]]; then
  echo "V07 deferral    : ENABLED (--defer-v07: ${V07_DEFER_REASON})"
else
  echo "V07 deferral    : NONE"
fi
echo "Log directory   : ${LOG_DIR}"
echo "================================================================="

FULL_VERIFY_TAG=""
if [[ ${DEFER_V07} -eq 1 ]]; then
  FULL_VERIFY_TAG=" [V07 DEFERRED]"
fi

if [[ ${DRY_RUN} -eq 1 ]]; then
  run_root_stage   "01_install_initial"    "Initial install (dry-run)"              bash "${INSTALL_SCRIPT}" --dry-run ${INSTALL_ARGS[@]+"${INSTALL_ARGS[@]}"} || handle_failure "01_install_initial" "$?"
  run_verify_stage "02_verify_initial"     "Initial full verification${FULL_VERIFY_TAG}" "full"                                                                 || handle_failure "02_verify_initial" "$?"
  run_root_stage   "03_rollback_unload"    "Profile unload (dry-run)"               bash "${ROLLBACK_SCRIPT}" --dry-run --unload-only                           || handle_failure "03_rollback_unload" "$?"
  run_verify_stage "04_verify_post_unload" "Post-unload fail-closed (rc=77) check"  "post-unload"                                                               || handle_failure "04_verify_post_unload" "$?"
  run_root_stage   "05_rollback_reload"    "Profile reload (dry-run)"               bash "${ROLLBACK_SCRIPT}" --dry-run --reload                                || handle_failure "05_rollback_reload" "$?"
  run_verify_stage "06_verify_post_reload" "Post-reload recovery verification"      "post-reload"                                                               || handle_failure "06_verify_post_reload" "$?"
  run_root_stage   "07_rollback_remove"    "Full removal (dry-run)"                 bash "${ROLLBACK_SCRIPT}" --dry-run --remove                                || handle_failure "07_rollback_remove" "$?"
  run_verify_stage "08_verify_post_remove" "Post-remove clean host verification"    "post-remove"                                                               || handle_failure "08_verify_post_remove" "$?"
  run_root_stage   "09_install_final"      "Final re-install (dry-run)"             bash "${INSTALL_SCRIPT}" --dry-run ${INSTALL_ARGS[@]+"${INSTALL_ARGS[@]}"} || handle_failure "09_install_final" "$?"
  run_verify_stage "10_verify_final"       "Final full verification${FULL_VERIFY_TAG}" "full"                                                                   || handle_failure "10_verify_final" "$?"

  if [[ ${DEFER_V07} -eq 1 ]]; then
    FINAL_HOST_STATE="DRY_RUN_PASSED_WITH_V07_DEFERRED (no host changes were made; V07 will be DEFERRED in stages 02 & 10)"
  else
    FINAL_HOST_STATE="DRY_RUN_PASSED (no host changes were made)"
  fi
  print_summary
  exit 0
fi

# Live 10-stage end-to-end execution (single owner sudo invocation)
run_root_stage   "01_install_initial"    "Initial install (install_evo.sh)"              bash "${INSTALL_SCRIPT}" ${INSTALL_ARGS[@]+"${INSTALL_ARGS[@]}"} || handle_failure "01_install_initial" "$?"
run_verify_stage "02_verify_initial"     "Initial full verification (V01-V09)${FULL_VERIFY_TAG}" "full"                                                   || handle_failure "02_verify_initial" "$?"
run_root_stage   "03_rollback_unload"    "Unload AppArmor profile (--unload-only)"       bash "${ROLLBACK_SCRIPT}" --unload-only                           || handle_failure "03_rollback_unload" "$?"
run_verify_stage "04_verify_post_unload" "Verify fail-closed rc=77 (post-unload)"        "post-unload"                                                     || handle_failure "04_verify_post_unload" "$?"
run_root_stage   "05_rollback_reload"    "Reload AppArmor profile (--reload)"            bash "${ROLLBACK_SCRIPT}" --reload                                || handle_failure "05_rollback_reload" "$?"
run_verify_stage "06_verify_post_reload" "Verify recovery after reload (post-reload)"    "post-reload"                                                     || handle_failure "06_verify_post_reload" "$?"
run_root_stage   "07_rollback_remove"    "Remove binary and profile (--remove)"          bash "${ROLLBACK_SCRIPT}" --remove                                || handle_failure "07_rollback_remove" "$?"
run_verify_stage "08_verify_post_remove" "Verify clean pre-install state (post-remove)"  "post-remove"                                                     || handle_failure "08_verify_post_remove" "$?"
run_root_stage   "09_install_final"      "Final re-install (install_evo.sh)"             bash "${INSTALL_SCRIPT}" ${INSTALL_ARGS[@]+"${INSTALL_ARGS[@]}"} || handle_failure "09_install_final" "$?"
run_verify_stage "10_verify_final"       "Final full verification (V01-V09)${FULL_VERIFY_TAG}" "full"                                                     || handle_failure "10_verify_final" "$?"

if [[ ${DEFER_V07} -eq 1 ]]; then
  FINAL_HOST_STATE="INSTALLED_WITH_DEFERRED_ITEMS (導入済み・V07延期あり — 全項目検証済みではありません。V07 EVO実証は保守窓等で別途実施必須)"
else
  FINAL_HOST_STATE="INSTALLED_AND_VERIFIED (全10段階合格・導入済み)"
fi
print_summary
export_logs_to_user
exit 0
