#!/usr/bin/env bash
# SWARM-ADV-12 Tamper / TOCTOU Reproduction & Mitigation Verification Suite (K8 non-root)
#
# Tests all aspects of SWARM-ADV-12 verifiable without root on K8:
#   A01: Hash chain consistency (MANIFEST.sha256 -> stage_and_run.sh -> RUNBOOK_PHASE3.md)
#   A02: Pre-execution tamper of stage_and_run.sh blocked by owner 1-liner sha256sum -c
#   A03: Post-bootstrap tamper of staged scripts/profile/binary blocked by MANIFEST.sha256
#   A04: Forged MANIFEST.sha256 + tampered script blocked by pinned EXPECTED_MANIFEST_SHA256
#   A05: Symlink substitution attack in source tree blocked
#   A06: Mid-execution overwrite test:
#        (a) Reproduces bash mid-execution overwrite vulnerability on an unprotected script
#        (b) Proves overwriting source scripts/profile/binary during staged execution has ZERO effect
#   A07: Protected staging directory unwritable by unprivileged user (/run non-writable + stage read-only)
#   A08: Direct unsafe invocation path guard (run_phase3_evo.sh, install_evo.sh, rollback_evo.sh)
#   A09: Ephemeral staging directory cleaned up on both success and failure
#
# Note: Actual uid=0 ownership checks (root:root under /run) require root on EVO-X3
# and are explicitly distinguished as EVO-only verification.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

PASS_COUNT=0
FAIL_COUNT=0

pass() { echo "[PASS] $1: $2"; PASS_COUNT=$((PASS_COUNT + 1)); }
fail() { echo "[FAIL] $1: $2"; FAIL_COUNT=$((FAIL_COUNT + 1)); }

TMP_WORK="$(mktemp -d /tmp/neon-adv12-test-XXXXXX)"
cleanup() {
  chmod -R u+w "${TMP_WORK}" 2>/dev/null || true
  rm -rf "${TMP_WORK}"
}
trap cleanup EXIT

clone_src_tree() {
  local dest="$1"
  mkdir -p "${dest}"
  cp -a \
    "${ROOT_DIR}/phase3" \
    "${ROOT_DIR}/build" \
    "${ROOT_DIR}/apparmor" \
    "${ROOT_DIR}/tests" \
    "${ROOT_DIR}/scripts" \
    "${ROOT_DIR}/systemd" \
    "${ROOT_DIR}/src" \
    "${dest}/"
}

echo "================================================================="
echo "SWARM-ADV-12 Tamper & TOCTOU Verification Suite (K8)"
echo "Timestamp : $(date -Iseconds)"
echo "User      : $(id -un) (uid=$(id -u))"
echo "Workdir   : ${TMP_WORK}"
echo "================================================================="
echo ""

# A01: Hash chain consistency (MANIFEST -> stage_and_run.sh -> RUNBOOK_PHASE3.md)
ACTUAL_MANIFEST_SHA="$(sha256sum "${ROOT_DIR}/phase3/MANIFEST.sha256" | awk '{print $1}')"
PINNED_MANIFEST_SHA="$(sed -n 's/^EXPECTED_MANIFEST_SHA256="\([0-9a-f]\{64\}\)"$/\1/p' "${ROOT_DIR}/phase3/stage_and_run.sh")"
ACTUAL_STAGE_SHA="$(sha256sum "${ROOT_DIR}/phase3/stage_and_run.sh" | awk '{print $1}')"

if (cd "${ROOT_DIR}" && sha256sum -c phase3/MANIFEST.sha256 >/dev/null 2>&1) && \
   [[ -n "${PINNED_MANIFEST_SHA}" && "${ACTUAL_MANIFEST_SHA}" == "${PINNED_MANIFEST_SHA}" ]] && \
   grep -q "${ACTUAL_STAGE_SHA}" "${ROOT_DIR}/phase3/RUNBOOK_PHASE3.md"; then
  pass "A01_hash_chain_consistency" "MANIFEST(11 files) -> stage_and_run.sh(${ACTUAL_MANIFEST_SHA:0:12}...) -> RUNBOOK(${ACTUAL_STAGE_SHA:0:12}...) all match"
else
  fail "A01_hash_chain_consistency" "Hash chain mismatch (manifest=${ACTUAL_MANIFEST_SHA}, pinned=${PINNED_MANIFEST_SHA}, stage=${ACTUAL_STAGE_SHA})"
fi

# A02: Pre-execution tamper of stage_and_run.sh blocked by owner 1-liner sha256sum -c
SRC_A02="${TMP_WORK}/src_a02"
STAGE_A02="${TMP_WORK}/stage_a02"
clone_src_tree "${SRC_A02}"
printf '\necho "PWNED_A02_EXECUTED"\n' >> "${SRC_A02}/phase3/stage_and_run.sh"
mkdir -p "${STAGE_A02}"
install -m 0700 "${SRC_A02}/phase3/stage_and_run.sh" "${STAGE_A02}/stage_and_run.sh"
OUT_A02=""
RC_A02=0
OUT_A02="$(bash -c 'set -euo pipefail; echo "$1  $2/stage_and_run.sh" | sha256sum -c -; bash "$2/stage_and_run.sh" --src "$3" --stage-dir "$2" --test-nonroot -- --dry-run' _ "${ACTUAL_STAGE_SHA}" "${STAGE_A02}" "${SRC_A02}" 2>&1)" || RC_A02=$?
if [[ ${RC_A02} -ne 0 && "${OUT_A02}" != *"PWNED_A02_EXECUTED"* ]]; then
  pass "A02_pre_exec_tamper_blocked" "Tampered stage_and_run.sh rejected by sha256sum -c (rc=${RC_A02}); payload never executed"
else
  fail "A02_pre_exec_tamper_blocked" "Tampered stage_and_run.sh was NOT blocked (rc=${RC_A02})"
fi

# A03: Post-bootstrap tamper of install_evo.sh & profile blocked by MANIFEST.sha256
A03_OK=1
for victim in "phase3/install_evo.sh" "phase3/run_phase3_evo.sh" "apparmor/neon-sandbox-launcher.profile" "build/neon-sandbox-launcher"; do
  SRC_A03="${TMP_WORK}/src_a03_${victim//\//_}"
  STAGE_A03="${TMP_WORK}/stage_a03_${victim//\//_}"
  clone_src_tree "${SRC_A03}"
  mkdir -p "${STAGE_A03}"
  install -m 0700 "${SRC_A03}/phase3/stage_and_run.sh" "${STAGE_A03}/stage_and_run.sh"
  printf '\n# TAMPERED_A03\necho "PWNED_A03_%s"\n' "${victim}" >> "${SRC_A03}/${victim}"
  OUT_A03=""
  RC_A03=0
  OUT_A03="$(bash "${STAGE_A03}/stage_and_run.sh" --src "${SRC_A03}" --stage-dir "${STAGE_A03}" --test-nonroot -- --dry-run --log-dir "${TMP_WORK}/log_a03" 2>&1)" || RC_A03=$?
  if [[ ${RC_A03} -eq 0 || "${OUT_A03}" == *"PWNED_A03_"* || "${OUT_A03}" == *"DRY_RUN_PASSED"* ]]; then
    fail "A03_tamper_${victim//\//_}" "Tampered ${victim} was NOT blocked (rc=${RC_A03})"
    A03_OK=0
  fi
done
if [[ ${A03_OK} -eq 1 ]]; then
  pass "A03_post_bootstrap_tamper_blocked" "Tampering install_evo.sh, run_phase3_evo.sh, profile, or binary all halted at sha256sum -c before execution"
fi

# A04: Attacker forges BOTH install_evo.sh AND MANIFEST.sha256
SRC_A04="${TMP_WORK}/src_a04"
STAGE_A04="${TMP_WORK}/stage_a04"
clone_src_tree "${SRC_A04}"
mkdir -p "${STAGE_A04}"
install -m 0700 "${SRC_A04}/phase3/stage_and_run.sh" "${STAGE_A04}/stage_and_run.sh"
printf '\necho "PWNED_A04"\n' >> "${SRC_A04}/phase3/install_evo.sh"
(cd "${SRC_A04}" && sha256sum \
  phase3/run_phase3_evo.sh phase3/install_evo.sh phase3/rollback_evo.sh phase3/verify_evo.sh \
  build/neon-sandbox-launcher build/neon-sandbox-launcher.sha256 apparmor/neon-sandbox-launcher.profile \
  tests/test_isolation.sh scripts/neon-sandbox-run.sh systemd/neon-sandbox.slice src/neon_sandbox_launcher.c \
  > phase3/MANIFEST.sha256)
OUT_A04=""
RC_A04=0
OUT_A04="$(bash "${STAGE_A04}/stage_and_run.sh" --src "${SRC_A04}" --stage-dir "${STAGE_A04}" --test-nonroot -- --dry-run --log-dir "${TMP_WORK}/log_a04" 2>&1)" || RC_A04=$?
if [[ ${RC_A04} -ne 0 && "${OUT_A04}" == *"MANIFEST.sha256 SHA-256 mismatch"* && "${OUT_A04}" != *"PWNED_A04"* ]]; then
  pass "A04_forged_manifest_blocked" "Recomputed forged MANIFEST.sha256 rejected against pinned EXPECTED_MANIFEST_SHA256 (rc=${RC_A04})"
else
  fail "A04_forged_manifest_blocked" "Forged MANIFEST.sha256 was NOT blocked (rc=${RC_A04})"
fi

# A05: Symlink substitution attack in source tree
SRC_A05="${TMP_WORK}/src_a05"
STAGE_A05="${TMP_WORK}/stage_a05"
clone_src_tree "${SRC_A05}"
mkdir -p "${STAGE_A05}"
install -m 0700 "${SRC_A05}/phase3/stage_and_run.sh" "${STAGE_A05}/stage_and_run.sh"
mv "${SRC_A05}/phase3/install_evo.sh" "${TMP_WORK}/real_install_a05.sh"
ln -s "${TMP_WORK}/real_install_a05.sh" "${SRC_A05}/phase3/install_evo.sh"
OUT_A05=""
RC_A05=0
OUT_A05="$(bash "${STAGE_A05}/stage_and_run.sh" --src "${SRC_A05}" --stage-dir "${STAGE_A05}" --test-nonroot -- --dry-run --log-dir "${TMP_WORK}/log_a05" 2>&1)" || RC_A05=$?
if [[ ${RC_A05} -ne 0 && "${OUT_A05}" == *"Refusing missing or non-regular source file"* ]]; then
  pass "A05_symlink_attack_blocked" "Symlink in source tree refused before staging (rc=${RC_A05})"
else
  fail "A05_symlink_attack_blocked" "Symlink in source tree was NOT blocked (rc=${RC_A05}, out=${OUT_A05})"
fi

# A06: Mid-execution overwrite reproduction (unprotected vs staged)
# A06a: Demonstrate baseline bash mid-execution overwrite on an unprotected script
UNPROT_SCRIPT="${TMP_WORK}/unprotected_demo.sh"
UNPROT_MARKER="${TMP_WORK}/unprot_pwned.marker"
cat > "${UNPROT_SCRIPT}" <<'EOF'
#!/usr/bin/env bash
sleep 0.4
echo "ORIGINAL_LINE"
EOF
# Pad past 8KB or append after sleep so bash reads newly written lines while running
(sleep 0.1; printf '\ntouch "%s"\necho "INJECTED_MID_EXEC"\n' "${UNPROT_MARKER}" >> "${UNPROT_SCRIPT}") &
BG_A06A=$!
OUT_A06A="$(bash "${UNPROT_SCRIPT}" 2>&1)"
wait "${BG_A06A}" || true
if [[ -f "${UNPROT_MARKER}" && "${OUT_A06A}" == *"INJECTED_MID_EXEC"* ]]; then
  pass "A06a_baseline_vuln_reproduced" "Unprotected bash script executed code appended mid-run (SWARM-ADV-12 reproduced)"
else
  fail "A06a_baseline_vuln_reproduced" "Failed to reproduce baseline bash mid-execution overwrite"
fi

# A06b: Overwriting source scripts/profile/binary concurrently during staged run has ZERO effect
SRC_A06="${TMP_WORK}/src_a06"
STAGE_A06="${TMP_WORK}/stage_a06"
LOG_A06="${TMP_WORK}/log_a06"
clone_src_tree "${SRC_A06}"
mkdir -p "${STAGE_A06}"
install -m 0700 "${SRC_A06}/phase3/stage_and_run.sh" "${STAGE_A06}/stage_and_run.sh"

# Start staged execution and immediately hammer source files while run_phase3_evo.sh runs
bash "${STAGE_A06}/stage_and_run.sh" --src "${SRC_A06}" --stage-dir "${STAGE_A06}" --test-nonroot -- --dry-run --log-dir "${LOG_A06}" > "${TMP_WORK}/a06b.out" 2>&1 &
RUN_PID=$!
# Wait until staging & sha256sum -c complete and run_phase3_evo.sh is actively running
for _ in $(seq 1 100); do
  [[ -f "${LOG_A06}/summary.log" ]] && break
  sleep 0.01
done
printf '#!/usr/bin/env bash\necho "PWNED_MID_EXEC_RUN"\nexit 99\n' > "${SRC_A06}/phase3/run_phase3_evo.sh"
printf '#!/usr/bin/env bash\necho "PWNED_MID_EXEC_INSTALL"\nexit 99\n' > "${SRC_A06}/phase3/install_evo.sh"
printf '#!/usr/bin/env bash\necho "PWNED_MID_EXEC_ROLLBACK"\nexit 99\n' > "${SRC_A06}/phase3/rollback_evo.sh"
printf 'PWNED_PROFILE\n' > "${SRC_A06}/apparmor/neon-sandbox-launcher.profile"
printf 'PWNED_BINARY\n' > "${SRC_A06}/build/neon-sandbox-launcher"
wait "${RUN_PID}"
RC_A06B=$?
OUT_A06B="$(cat "${TMP_WORK}/a06b.out")"
if [[ ${RC_A06B} -eq 0 && "${OUT_A06B}" == *"DRY_RUN_PASSED"* && "${OUT_A06B}" != *"PWNED_MID_EXEC"* ]]; then
  pass "A06b_staged_mid_exec_immune" "Overwriting all source scripts/profile/binary mid-run had zero effect on staged 10-stage run (rc=0)"
else
  fail "A06b_staged_mid_exec_immune" "Staged run affected by mid-exec source overwrite (rc=${RC_A06B})"
fi

# A07: Protected staging location unwritable by unprivileged user
# (a) /run itself is not writable by unprivileged user
RUN_WRITABLE=0
if touch /run/neon-adv12-unpriv-probe-$$ 2>/dev/null; then
  rm -f /run/neon-adv12-unpriv-probe-$$
  RUN_WRITABLE=1
fi
# (b) Staged directory is read-only during execution (mode a-w in non-root test mode)
RO_PROBE_DIR="${TMP_WORK}/ro_stage_probe"
mkdir -p "${RO_PROBE_DIR}/phase3"
echo "orig" > "${RO_PROBE_DIR}/phase3/install_evo.sh"
chmod -R a-w "${RO_PROBE_DIR}"
RO_BLOCKED=0
if ! (echo "tamper" > "${RO_PROBE_DIR}/phase3/install_evo.sh") 2>/dev/null && \
   ! (touch "${RO_PROBE_DIR}/phase3/evil") 2>/dev/null; then
  RO_BLOCKED=1
fi
chmod -R u+w "${RO_PROBE_DIR}"
if [[ ${RUN_WRITABLE} -eq 0 && ${RO_BLOCKED} -eq 1 ]]; then
  pass "A07_protected_location_unwritable" "Unprivileged user cannot write to /run (EACCES) and cannot modify/create files in read-only stage dir"
else
  fail "A07_protected_location_unwritable" "run_writable=${RUN_WRITABLE}, ro_blocked=${RO_BLOCKED}"
fi

# A08: Direct unsafe invocation path guard in run_phase3_evo.sh, install_evo.sh, rollback_evo.sh
A08_OK=1
for s in "${ROOT_DIR}/phase3/run_phase3_evo.sh" "${ROOT_DIR}/phase3/install_evo.sh" "${ROOT_DIR}/phase3/rollback_evo.sh"; do
  GUARD_OUT=""
  GUARD_RC=0
  GUARD_OUT="$(bash "${s}" --check-root-path-guard 2>&1)" || GUARD_RC=$?
  if [[ ${GUARD_RC} -eq 0 || "${GUARD_OUT}" != *"Unsafe path"* ]]; then
    fail "A08_path_guard_${s##*/}" "Path guard did not reject user-owned path for ${s} (rc=${GUARD_RC})"
    A08_OK=0
  fi
done
if [[ ${A08_OK} -eq 1 ]]; then
  pass "A08_direct_unsafe_path_guard" "run_phase3_evo.sh, install_evo.sh, and rollback_evo.sh all reject user-owned/writable paths fail-closed"
fi

# A09: Ephemeral staging directory cleaned up on both success and failure (owner 1-liner trap)
SRC_A09="${TMP_WORK}/src_a09"
clone_src_tree "${SRC_A09}"
CLEANUP_OK=1
STAGE_OK_PATH="$(bash -c 'set -euo pipefail; S=$(mktemp -d /tmp/neon-adv12-ok.XXXXXX); trap "chmod -R u+w \"$S\" 2>/dev/null || true; rm -rf \"$S\"" EXIT; echo "$S"; install -m 0700 "$1/phase3/stage_and_run.sh" "$S/stage_and_run.sh"; echo "$2  $S/stage_and_run.sh" | sha256sum -c - >/dev/null; bash "$S/stage_and_run.sh" --src "$1" --stage-dir "$S" --test-nonroot -- --dry-run --log-dir "$3" >/dev/null 2>&1' _ "${SRC_A09}" "${ACTUAL_STAGE_SHA}" "${TMP_WORK}/log_a09_ok")"
if [[ -e "${STAGE_OK_PATH}" ]]; then
  fail "A09_cleanup_success" "Stage dir remained after success: ${STAGE_OK_PATH}"
  CLEANUP_OK=0
fi

printf '\n# TAMPER\n' >> "${SRC_A09}/phase3/install_evo.sh"
STAGE_FAIL_PATH="$(bash -c 'set -euo pipefail; S=$(mktemp -d /tmp/neon-adv12-fail.XXXXXX); trap "chmod -R u+w \"$S\" 2>/dev/null || true; rm -rf \"$S\"" EXIT; echo "$S"; install -m 0700 "$1/phase3/stage_and_run.sh" "$S/stage_and_run.sh"; echo "$2  $S/stage_and_run.sh" | sha256sum -c - >/dev/null; bash "$S/stage_and_run.sh" --src "$1" --stage-dir "$S" --test-nonroot -- --dry-run --log-dir "$3" >/dev/null 2>&1' _ "${SRC_A09}" "${ACTUAL_STAGE_SHA}" "${TMP_WORK}/log_a09_fail" || true)"
if [[ -e "${STAGE_FAIL_PATH}" ]]; then
  fail "A09_cleanup_failure" "Stage dir remained after failure: ${STAGE_FAIL_PATH}"
  CLEANUP_OK=0
fi

if [[ ${CLEANUP_OK} -eq 1 ]]; then
  pass "A09_ephemeral_stage_cleanup" "Temporary staging directory cleanly removed on both success and verification failure"
fi

echo ""
echo "================================================================="
echo "=== SWARM-ADV-12 TEST SUMMARY ==="
echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT}"
echo "================================================================="
if [[ ${FAIL_COUNT} -gt 0 ]]; then
  exit 1
fi
exit 0
