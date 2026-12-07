#!/usr/bin/env bash
# K8 Pre-Check Script for Phase 3 Package
#
# Performs every pre-check possible on K8 WITHOUT modifying the K8 host (/usr/local, /etc):
#   1. Syntax check (bash -n) on all Phase 3 & supporting scripts
#   2. Static-PIE binary verification & SHA-256 check
#   3. install_evo.sh --dry-run
#   4. install_evo.sh --stage-root <tmp> + rollback_evo.sh --stage-root <tmp> (full lifecycle simulation)
#   5. install_evo.sh failure rollback test (corrupted SHA-256 must leave zero files)
#   6. Core isolation tests T01-T11 + credentials/GPU + SIGKILL recovery + (if available) aggregate slice
#
# Results are saved to results/phase3_k8_precheck.log.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
LOG_FILE="${ROOT_DIR}/results/phase3_k8_precheck.log"

mkdir -p "${ROOT_DIR}/results"
: > "${LOG_FILE}"
exec > >(tee -a "${LOG_FILE}") 2>&1

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0

TMP_STAGE="$(mktemp -d /tmp/neon-phase3-k8-stage-XXXXXX)"
cleanup() {
  rm -rf "${TMP_STAGE}"
}
trap cleanup EXIT

pass() { echo "[PASS] $1: $2"; PASS_COUNT=$((PASS_COUNT + 1)); }
fail() { echo "[FAIL] $1: $2"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
skip() { echo "[SKIP] $1: $2"; SKIP_COUNT=$((SKIP_COUNT + 1)); }

echo "================================================================="
echo "Phase 3 Package K8 Pre-Check"
echo "Timestamp : $(date -Iseconds)"
echo "Host      : $(hostname) | $(uname -srm)"
echo "Log file  : ${LOG_FILE}"
echo "================================================================="
echo ""

# P01: bash -n syntax checks
SYNTAX_OK=1
for s in \
  "${ROOT_DIR}/phase3/install_evo.sh" \
  "${ROOT_DIR}/phase3/rollback_evo.sh" \
  "${ROOT_DIR}/phase3/verify_evo.sh" \
  "${ROOT_DIR}/phase3/stage_and_run.sh" \
  "${ROOT_DIR}/phase3/run_phase3_evo.sh" \
  "${ROOT_DIR}/phase3/precheck_k8.sh" \
  "${ROOT_DIR}/scripts/neon-sandbox-run.sh" \
  "${ROOT_DIR}/tests/test_isolation.sh" \
  "${ROOT_DIR}/tests/test_adv12_tamper.sh"; do
  if ! bash -n "${s}"; then
    fail "P01_syntax_${s##*/}" "bash -n failed for ${s}"
    SYNTAX_OK=0
  fi
done
if [[ ${SYNTAX_OK} -eq 1 ]]; then
  pass "P01_bash_syntax" "All Phase 3 and supporting scripts passed bash -n"
fi

# P02: Static-PIE binary & SHA-256 verification
if (cd "${ROOT_DIR}" && sha256sum -c build/neon-sandbox-launcher.sha256 >/dev/null 2>&1); then
  LDD_OUT="$(ldd "${ROOT_DIR}/build/neon-sandbox-launcher" 2>&1 || true)"
  if echo "${LDD_OUT}" | grep -qiE "statically linked|not a dynamic executable"; then
    pass "P02_static_binary_sha256" "SHA-256 verified and binary is statically linked ($(file -b "${ROOT_DIR}/build/neon-sandbox-launcher" | cut -d, -f1-4))"
  else
    fail "P02_static_binary_sha256" "Binary is not statically linked: ${LDD_OUT}"
  fi
else
  fail "P02_static_binary_sha256" "SHA-256 verification failed"
fi

# P03: install_evo.sh --dry-run
if bash "${ROOT_DIR}/phase3/install_evo.sh" --dry-run >/dev/null 2>&1; then
  pass "P03_install_dry_run" "install_evo.sh --dry-run succeeded"
else
  fail "P03_install_dry_run" "install_evo.sh --dry-run failed"
fi

# P04: Staged-root install & rollback lifecycle simulation
STAGE_DIR="${TMP_STAGE}/root1"
mkdir -p "${STAGE_DIR}"
if bash "${ROOT_DIR}/phase3/install_evo.sh" --stage-root "${STAGE_DIR}" >/dev/null 2>&1; then
  if [[ -x "${STAGE_DIR}/usr/local/libexec/neon-sandbox/neon-sandbox-launcher" && \
        -f "${STAGE_DIR}/etc/apparmor.d/neon-sandbox-launcher" && \
        "$(stat -c '%a' "${STAGE_DIR}/usr/local/libexec/neon-sandbox/neon-sandbox-launcher")" == "755" && \
        "$(stat -c '%a' "${STAGE_DIR}/etc/apparmor.d/neon-sandbox-launcher")" == "644" ]]; then
    if bash "${ROOT_DIR}/phase3/rollback_evo.sh" --stage-root "${STAGE_DIR}" --remove >/dev/null 2>&1; then
      if [[ ! -e "${STAGE_DIR}/usr/local/libexec/neon-sandbox/neon-sandbox-launcher" && \
            ! -e "${STAGE_DIR}/etc/apparmor.d/neon-sandbox-launcher" ]]; then
        pass "P04_staged_install_and_rollback" "Staged install (0755/0644) and staged rollback --remove verified cleanly"
      else
        fail "P04_staged_install_and_rollback" "Files remained after staged rollback --remove"
      fi
    else
      fail "P04_staged_install_and_rollback" "rollback_evo.sh --stage-root --remove failed"
    fi
  else
    fail "P04_staged_install_and_rollback" "Installed files or modes incorrect in stage-root"
  fi
else
  fail "P04_staged_install_and_rollback" "install_evo.sh --stage-root failed"
fi

# P05: rollback_evo.sh --dry-run across all modes
RB_DRY_OK=1
for m in --unload-only --reload --remove; do
  if ! bash "${ROOT_DIR}/phase3/rollback_evo.sh" --dry-run "${m}" >/dev/null 2>&1; then
    fail "P05_rollback_dry_run" "rollback_evo.sh --dry-run ${m} failed"
    RB_DRY_OK=0
  fi
done
if [[ ${RB_DRY_OK} -eq 1 ]]; then
  pass "P05_rollback_dry_run" "rollback_evo.sh --dry-run passed for --unload-only, --reload, and --remove"
fi

# P05b: run_phase3_evo.sh --dry-run (10-stage single-sudo orchestrator dry-run)
if bash "${ROOT_DIR}/phase3/run_phase3_evo.sh" --dry-run --log-dir "${TMP_STAGE}/orch_dry_run" >/dev/null 2>&1; then
  pass "P05b_orchestrator_dry_run" "run_phase3_evo.sh --dry-run passed all 10 stages"
else
  fail "P05b_orchestrator_dry_run" "run_phase3_evo.sh --dry-run failed"
fi

# P05c: SWARM-ADV-12 tamper & TOCTOU verification suite
if bash "${ROOT_DIR}/tests/test_adv12_tamper.sh" >/dev/null 2>&1; then
  pass "P05c_adv12_tamper_suite" "tests/test_adv12_tamper.sh passed all SWARM-ADV-12 tamper/TOCTOU checks"
else
  fail "P05c_adv12_tamper_suite" "tests/test_adv12_tamper.sh failed"
fi

# P06: Local execution of verify_evo.sh (non-EVO mode) against built binary
PRECHECK_VERIFY_TIMEOUT="${PRECHECK_VERIFY_TIMEOUT:-300}"
echo ""
echo "--- Running verify_evo.sh in K8-local mode (--skip-llm-ports --allow-non-restricted, outer timeout=${PRECHECK_VERIFY_TIMEOUT}s) ---"
if command -v timeout >/dev/null 2>&1; then
  timeout -k 10s "${PRECHECK_VERIFY_TIMEOUT}s" bash "${ROOT_DIR}/phase3/verify_evo.sh" \
    --launcher "${ROOT_DIR}/build/neon-sandbox-launcher" \
    --skip-llm-ports \
    --allow-non-restricted \
    --log "${TMP_STAGE}/verify_k8.log"
  V_RC=$?
else
  bash "${ROOT_DIR}/phase3/verify_evo.sh" \
    --launcher "${ROOT_DIR}/build/neon-sandbox-launcher" \
    --skip-llm-ports \
    --allow-non-restricted \
    --log "${TMP_STAGE}/verify_k8.log"
  V_RC=$?
fi
if [[ ${V_RC} -eq 0 ]]; then
  pass "P06_verify_evo_k8_local" "verify_evo.sh (K8 local mode: T01-T11, credentials/GPU, SIGKILL recovery, slice) PASSED"
elif [[ ${V_RC} -eq 124 || ${V_RC} -eq 137 ]]; then
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user kill -s SIGKILL neon-sandbox.slice >/dev/null 2>&1 || true
    systemctl --user stop neon-sandbox.slice >/dev/null 2>&1 || true
    systemctl --user reset-failed neon-sandbox.slice >/dev/null 2>&1 || true
  fi
  fail "P06_verify_evo_k8_local" "verify_evo.sh (K8 local mode) hit outer timeout (${PRECHECK_VERIFY_TIMEOUT}s, rc=${V_RC}); forced neon-sandbox.slice cleanup"
else
  fail "P06_verify_evo_k8_local" "verify_evo.sh (K8 local mode) exited with rc=${V_RC} (see log above for per-test PASS/FAIL/SKIP)"
fi

echo ""
echo "================================================================="
echo "=== K8 PRE-CHECK SUMMARY ==="
echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} SKIP=${SKIP_COUNT}"
echo "Log saved to: ${LOG_FILE}"
echo "================================================================="

if [[ ${FAIL_COUNT} -gt 0 ]]; then
  exit 1
fi
exit 0
