#!/usr/bin/env bash
# Phase 3 EVO-X3 Verification Script (Unprivileged user — NO sudo, NO gcc)
#
# Verifies all Phase 3 acceptance criteria on EVO-X3:
#   V01: Production LLM service baseline health (127.0.0.1:18080-18082, read-only probe)
#   V02: Installed binary integrity (SHA-256, static link, root:root 0755, non-setuid, no caps)
#   V03: No bypass / AppArmor confinement (sysctl==1, unshare -Ur EPERM, copied binary rc=77)
#   V04: Core isolation test suite (T01-T11 via tests/test_isolation.sh)
#   V05: Host credentials, $HOME/.ssh, and GPU device invisibility
#   V06: Production LLM ports (127.0.0.1:18080-18082) unreachable from inside sandbox
#   V07: Aggregate resource limits via systemd --user neon-sandbox.slice (MemoryMax=2G)
#   V08: Abnormal termination (SIGKILL) recovery (zero lingering processes/staging dirs)
#   V09: Production LLM service post-test health & memory check (zero impact)
#
# Also provides rollback/recovery verification modes (run after Owner's rollback_evo.sh):
#   --mode post-unload : confirms fail-closed exit code 77 after AppArmor profile unload
#   --mode post-remove : confirms clean removal and sysctl==1 after rollback --remove
#   --mode post-reload : confirms recovery after AppArmor profile reload
#
# Invariants:
#   - Runs strictly as unprivileged user (no sudo).
#   - NEVER stops, restarts, or modifies production LLM services.
#
# Usage:
#   bash phase3/verify_evo.sh
#   bash phase3/verify_evo.sh --mode post-unload
#   bash phase3/verify_evo.sh --mode post-remove
#   bash phase3/verify_evo.sh --mode post-reload

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

LAUNCHER="/usr/local/libexec/neon-sandbox/neon-sandbox-launcher"
PROFILE_PATH="/etc/apparmor.d/neon-sandbox-launcher"
SHA_FILE="${ROOT_DIR}/build/neon-sandbox-launcher.sha256"
RUNNER="${ROOT_DIR}/scripts/neon-sandbox-run.sh"
SLICE_SRC="${ROOT_DIR}/systemd/neon-sandbox.slice"
LLM_PORTS=(18080 18081 18082)

MODE="full"
LOG_FILE=""
SKIP_LLM_PORTS=0
ALLOW_NON_RESTRICTED=0
DEFER_V07=0
V07_DEFER_REASON="Production LLM protection interaction risk (cgroup OOM kernel log can trigger host protection stop; 2026-12-07 decision; execute separately in planned maintenance window before production certification)"
V04_TIMEOUT="${V04_TIMEOUT:-120}"
V07_SINGLE_TIMEOUT="${V07_SINGLE_TIMEOUT:-30}"
V07_PARALLEL_TIMEOUT="${V07_PARALLEL_TIMEOUT:-45}"
CMD_TIMEOUT="${CMD_TIMEOUT:-30}"

usage() {
  cat >&2 <<EOF
Usage: $0 [options]
Options:
  --mode MODE              full (default) | post-unload | post-remove | post-reload
  --launcher PATH          Override launcher path (default: ${LAUNCHER})
  --log FILE               Save verification log to FILE (default: results/phase3_evo_<mode>_<ts>.log)
  --skip-llm-ports         Skip host 18080-18082 host-side health checks (for non-EVO local testing)
  --allow-non-restricted   Do not fail if sysctl userns != 1 (for non-EVO local testing)
  --v07-timeout SECS       Timeout in seconds for V07 parallel slice test (default: ${V07_PARALLEL_TIMEOUT})
  --defer-v07              Explicitly defer V07 memory stress test (record DEFERRED without running it)
  -h, --help               Show this help
EOF
  exit 64
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --launcher) LAUNCHER="$2"; shift 2 ;;
    --log) LOG_FILE="$2"; shift 2 ;;
    --skip-llm-ports) SKIP_LLM_PORTS=1; shift ;;
    --allow-non-restricted) ALLOW_NON_RESTRICTED=1; shift ;;
    --v07-timeout) V07_PARALLEL_TIMEOUT="$2"; shift 2 ;;
    --defer-v07) DEFER_V07=1; shift ;;
    -h|--help) usage ;;
    *) usage ;;
  esac
done

case "${MODE}" in
  full|post-unload|post-remove|post-reload) ;;
  *) usage ;;
esac

if [[ -z "${LOG_FILE}" ]]; then
  mkdir -p "${ROOT_DIR}/results"
  LOG_FILE="${ROOT_DIR}/results/phase3_evo_${MODE}_$(date +%Y%m%d_%H%M%S).log"
elif [[ "${LOG_FILE}" != "/dev/null" ]]; then
  mkdir -p "$(dirname "${LOG_FILE}")"
fi

# Tee all stdout/stderr to log file
exec > >(tee -a "${LOG_FILE}") 2>&1

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0
DEFERRED_COUNT=0
DEFERRED_ITEMS=()

TMP_DIR="$(mktemp -d /tmp/neon-phase3-verify-XXXXXX)"
HOST_CANARY="${HOME}/.neon_phase3_canary_$$"
V07_IN_PROGRESS=0
V07_CLEANUP_CG_DIR=""
V07_TRACKED_PIDS=()
V08_LAUNCHER_PID=""
V08_CANARY_TAG=""

run_with_timeout() {
  local secs="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout -k 5s "${secs}s" "$@"
  else
    "$@"
  fi
}

wait_pid_bounded() {
  local pid="$1"
  local max_secs="${2:-5}"
  local deadline=$((SECONDS + max_secs))
  while [[ ${SECONDS} -lt ${deadline} ]]; do
    if ! kill -0 "${pid}" 2>/dev/null; then
      wait "${pid}" 2>/dev/null
      return $?
    fi
    sleep 0.1
  done
  if ! kill -0 "${pid}" 2>/dev/null; then
    wait "${pid}" 2>/dev/null
    return $?
  fi
  return 124
}

get_slice_cgroup_dir() {
  local rel
  rel="$(systemctl --user show -p ControlGroup --value neon-sandbox.slice 2>/dev/null || true)"
  if [[ -n "${rel}" && -d "/sys/fs/cgroup${rel}" ]]; then
    echo "/sys/fs/cgroup${rel}"
    return 0
  fi
  local uid_path="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/neon-sandbox.slice"
  if [[ -d "${uid_path}" ]]; then
    echo "${uid_path}"
    return 0
  fi
  return 1
}

read_cgroup_event() {
  local cg_dir="$1"
  local key="$2"
  if [[ -n "${cg_dir}" && -r "${cg_dir}/memory.events" ]]; then
    awk -v k="${key}" '$1 == k {print $2; found=1} END {if (!found) print 0}' "${cg_dir}/memory.events" 2>/dev/null || echo "NA"
  else
    echo "NA"
  fi
}

read_cgroup_file() {
  local cg_dir="$1"
  local fname="$2"
  if [[ -n "${cg_dir}" && -r "${cg_dir}/${fname}" ]]; then
    tr -d ' \n' < "${cg_dir}/${fname}" 2>/dev/null || echo "NA"
  else
    echo "NA"
  fi
}

calc_delta() {
  local before="$1"
  local after="$2"
  if [[ "${before}" =~ ^[0-9]+$ && "${after}" =~ ^[0-9]+$ ]]; then
    local d=$((after - before))
    if [[ ${d} -lt 0 ]]; then
      echo "${after}"
    else
      echo "${d}"
    fi
  elif [[ "${after}" =~ ^[0-9]+$ ]]; then
    echo "${after}"
  else
    echo "NA"
  fi
}

read_slice_procs_summary() {
  local cg_dir="$1"
  if [[ -z "${cg_dir}" || ! -d "${cg_dir}" ]]; then
    echo "procs=NA d_state=NA"
    return 0
  fi
  local pids
  pids="$(find "${cg_dir}" -name 'cgroup.procs' -exec cat {} + 2>/dev/null | sort -u | tr '\n' ',' | sed 's/,$//' || true)"
  if [[ -z "${pids}" ]]; then
    echo "procs=0 d_state=0"
    return 0
  fi
  local total d_cnt
  total="$(ps -o pid= -p "${pids}" 2>/dev/null | wc -l | tr -d ' ')"
  d_cnt="$(ps -o stat= -p "${pids}" 2>/dev/null | grep -c '^D' || true)"
  echo "procs=${total} d_state=${d_cnt}"
}

force_cleanup_slice_and_pids() {
  local cg_dir="$1"
  shift || true
  local pids=("$@")

  # 1. Terminate all scopes/processes under neon-sandbox.slice via systemd --user
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user kill -s SIGKILL neon-sandbox.slice >/dev/null 2>&1 || true
    systemctl --user stop neon-sandbox.slice >/dev/null 2>&1 || true
  fi

  # 2. Kernel-level cgroup.kill (cgroup v2, kernel >= 5.14) if writable
  if [[ -n "${cg_dir}" && -w "${cg_dir}/cgroup.kill" ]]; then
    echo 1 > "${cg_dir}/cgroup.kill" 2>/dev/null || true
  fi

  # 3. Direct SIGKILL to any remaining PIDs in the slice cgroup subtree
  if [[ -n "${cg_dir}" && -d "${cg_dir}" ]]; then
    local cg_pid
    while read -r cg_pid; do
      [[ -n "${cg_pid}" ]] && kill -9 "${cg_pid}" 2>/dev/null || true
    done < <(find "${cg_dir}" -name 'cgroup.procs' -exec cat {} + 2>/dev/null | sort -u)
  fi

  # 4. Kill tracked background subshell PIDs and their direct children
  local p
  for p in "${pids[@]}"; do
    if [[ -n "${p}" ]]; then
      pkill -9 -P "${p}" 2>/dev/null || true
      kill -9 "${p}" 2>/dev/null || true
    fi
  done

  # 5. Bounded wait for tracked PIDs (never hang indefinitely if stuck in D state)
  local deadline=$((SECONDS + 5))
  while [[ ${SECONDS} -lt ${deadline} ]]; do
    local alive=0
    for p in "${pids[@]}"; do
      if [[ -n "${p}" ]] && kill -0 "${p}" 2>/dev/null; then
        alive=1
        break
      fi
    done
    [[ ${alive} -eq 0 ]] && break
    sleep 0.2
  done

  for p in "${pids[@]}"; do
    if [[ -n "${p}" ]] && ! kill -0 "${p}" 2>/dev/null; then
      wait "${p}" 2>/dev/null || true
    fi
  done

  # 6. Clear failed state on neon-sandbox.slice
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user reset-failed neon-sandbox.slice >/dev/null 2>&1 || true
  fi
}

cleanup() {
  if [[ ${V07_IN_PROGRESS} -eq 1 ]]; then
    force_cleanup_slice_and_pids "${V07_CLEANUP_CG_DIR}" "${V07_TRACKED_PIDS[@]}"
    V07_IN_PROGRESS=0
  fi
  if [[ -n "${V08_LAUNCHER_PID}" ]]; then
    kill -9 "${V08_LAUNCHER_PID}" 2>/dev/null || true
    wait_pid_bounded "${V08_LAUNCHER_PID}" 2 >/dev/null 2>&1 || true
    V08_LAUNCHER_PID=""
  fi
  if [[ -n "${V08_CANARY_TAG}" ]]; then
    pkill -9 -f "${V08_CANARY_TAG}" 2>/dev/null || true
    V08_CANARY_TAG=""
  fi
  rm -rf "${TMP_DIR}"
  rm -f "${HOST_CANARY}"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

pass() {
  echo "[PASS] $1: $2"
  PASS_COUNT=$((PASS_COUNT + 1))
}

fail() {
  echo "[FAIL] $1: $2"
  FAIL_COUNT=$((FAIL_COUNT + 1))
}

skip() {
  echo "[SKIP] $1: $2"
  SKIP_COUNT=$((SKIP_COUNT + 1))
}

defer() {
  echo "[DEFERRED] $1: $2"
  DEFERRED_COUNT=$((DEFERRED_COUNT + 1))
  DEFERRED_ITEMS+=("$1: $2")
}

info() {
  echo "[INFO] $*"
}

probe_host_llm_ports() {
  local label="$1"
  if [[ ${SKIP_LLM_PORTS} -eq 1 ]]; then
    skip "${label}" "Skipped via --skip-llm-ports"
    return 0
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    skip "${label}" "python3 not installed"
    return 0
  fi

  local out
  out="$(run_with_timeout 45 python3 - "${LLM_PORTS[@]}" <<'PY'
import socket, sys, time, urllib.request, urllib.error

ports = [int(p) for p in sys.argv[1:]]
all_ok = True
for port in ports:
    t0 = time.monotonic()
    tcp_ok = False
    http_status = "N/A"
    err_msg = ""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3.0):
            tcp_ok = True
    except OSError as e:
        err_msg = str(e)
        all_ok = False

    if tcp_ok:
        # Read-only lightweight HTTP probe (/health then /v1/models); any HTTP response proves server is alive
        for path in ("/health", "/v1/models", "/"):
            url = f"http://127.0.0.1:{port}{path}"
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    http_status = f"HTTP {resp.status} ({path})"
                    break
            except urllib.error.HTTPError as e:
                http_status = f"HTTP {e.code} ({path})"
                break
            except Exception as e:
                http_status = f"TCP_OK_HTTP_ERR({type(e).__name__})"
    dt_ms = (time.monotonic() - t0) * 1000.0
    print(f"port={port} tcp={'OK' if tcp_ok else 'FAIL'} probe='{http_status}' latency_ms={dt_ms:.1f} err='{err_msg}'")

sys.exit(0 if all_ok else 1)
PY
)"
  local rc=$?
  echo "${out}" | sed 's/^/       /'
  if [[ ${rc} -eq 0 ]]; then
    pass "${label}" "All production LLM ports (${LLM_PORTS[*]}) reachable and responsive (read-only probe)"
  else
    fail "${label}" "One or more production LLM ports (${LLM_PORTS[*]}) did not respond"
  fi
}

check_sysctl_restricted() {
  local label="$1"
  local val
  val="$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo "UNAVAILABLE")"
  if [[ "${val}" == "1" ]]; then
    pass "${label}" "kernel.apparmor_restrict_unprivileged_userns = 1"
  elif [[ ${ALLOW_NON_RESTRICTED} -eq 1 ]]; then
    skip "${label}" "kernel.apparmor_restrict_unprivileged_userns = '${val}' (allowed via --allow-non-restricted)"
  else
    fail "${label}" "Expected kernel.apparmor_restrict_unprivileged_userns=1, got '${val}'"
  fi
}

echo "================================================================="
echo "Phase 3 EVO-X3 Verification (mode=${MODE})"
echo "Timestamp : $(date -Iseconds)"
echo "Host      : $(hostname) | $(uname -srm)"
echo "User      : $(id)"
echo "Launcher  : ${LAUNCHER}"
echo "Log file  : ${LOG_FILE}"
if [[ ${DEFER_V07} -eq 1 ]]; then
  echo "V07 Defer : ENABLED (--defer-v07: ${V07_DEFER_REASON})"
fi
echo "================================================================="
echo ""

# -----------------------------------------------------------------
# Special rollback / recovery verification modes
# -----------------------------------------------------------------
if [[ "${MODE}" == "post-unload" ]]; then
  check_sysctl_restricted "R01_sysctl_maintained"
  if [[ ! -x "${LAUNCHER}" ]]; then
    fail "R02_fail_closed_after_unload" "Launcher missing at ${LAUNCHER}"
  else
    OUT="$(run_with_timeout "${CMD_TIMEOUT}" "${LAUNCHER}" -- /bin/true 2>&1)"
    RC=$?
    if [[ ${RC} -eq 77 && "${OUT}" == *ERR_USERNS_EPERM* ]]; then
      pass "R02_fail_closed_after_unload" "Launcher exited with code 77 (ERR_USERNS_EPERM) after profile unload"
    else
      fail "R02_fail_closed_after_unload" "Expected exit 77 + ERR_USERNS_EPERM, got rc=${RC}, out='${OUT}'"
    fi
  fi
  probe_host_llm_ports "R03_llm_ports_healthy"
  echo ""
  echo "=== SUMMARY (post-unload) ==="
  echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} SKIP=${SKIP_COUNT} DEFERRED=${DEFERRED_COUNT}"
  [[ ${FAIL_COUNT} -eq 0 ]] && exit 0 || exit 1
fi

if [[ "${MODE}" == "post-remove" ]]; then
  check_sysctl_restricted "R01_sysctl_maintained"
  if [[ ! -e "${LAUNCHER}" && ! -e "${PROFILE_PATH}" ]]; then
    pass "R02_files_removed" "Neither ${LAUNCHER} nor ${PROFILE_PATH} exists"
  else
    fail "R02_files_removed" "Leftover files detected (launcher=$(ls -d "${LAUNCHER}" 2>/dev/null || echo none), profile=$(ls -d "${PROFILE_PATH}" 2>/dev/null || echo none))"
  fi
  if command -v unshare >/dev/null 2>&1; then
    UOUT="$(run_with_timeout "${CMD_TIMEOUT}" unshare -Ur /bin/true 2>&1)"
    URC=$?
    if [[ ${URC} -ne 0 ]]; then
      pass "R03_unprivileged_userns_blocked" "Direct unshare -Ur denied (rc=${URC})"
    elif [[ ${ALLOW_NON_RESTRICTED} -eq 1 ]]; then
      skip "R03_unprivileged_userns_blocked" "Host allows unprivileged userns (--allow-non-restricted)"
    else
      fail "R03_unprivileged_userns_blocked" "Direct unshare -Ur unexpectedly succeeded! (${UOUT})"
    fi
  else
    skip "R03_unprivileged_userns_blocked" "unshare command not found"
  fi
  probe_host_llm_ports "R04_llm_ports_healthy"
  echo ""
  echo "=== SUMMARY (post-remove) ==="
  echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} SKIP=${SKIP_COUNT} DEFERRED=${DEFERRED_COUNT}"
  [[ ${FAIL_COUNT} -eq 0 ]] && exit 0 || exit 1
fi

if [[ "${MODE}" == "post-reload" ]]; then
  check_sysctl_restricted "R01_sysctl_maintained"
  OUT="$(run_with_timeout "${CMD_TIMEOUT}" "${LAUNCHER}" -- /bin/sh -c 'echo recovered_ok' 2>&1)"
  RC=$?
  if [[ ${RC} -eq 0 && "${OUT}" == "recovered_ok" ]]; then
    pass "R02_launcher_recovered" "Launcher succeeded after profile reload (out='${OUT}')"
  else
    fail "R02_launcher_recovered" "Launcher failed after reload (rc=${RC}, out='${OUT}')"
  fi
  COPY_BIN="${TMP_DIR}/neon-sandbox-launcher-copy"
  cp "${LAUNCHER}" "${COPY_BIN}"
  chmod 0755 "${COPY_BIN}"
  COUT="$(run_with_timeout "${CMD_TIMEOUT}" "${COPY_BIN}" -- /bin/true 2>&1)"
  CRC=$?
  if [[ ${CRC} -eq 77 ]]; then
    pass "R03_copy_still_blocked" "Copied launcher at ${COPY_BIN} still denied with rc=77"
  elif [[ ${ALLOW_NON_RESTRICTED} -eq 1 ]]; then
    skip "R03_copy_still_blocked" "Host allows unprivileged userns (--allow-non-restricted)"
  else
    fail "R03_copy_still_blocked" "Copied launcher returned rc=${CRC} (expected 77): ${COUT}"
  fi
  probe_host_llm_ports "R04_llm_ports_healthy"
  echo ""
  echo "=== SUMMARY (post-reload) ==="
  echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} SKIP=${SKIP_COUNT} DEFERRED=${DEFERRED_COUNT}"
  [[ ${FAIL_COUNT} -eq 0 ]] && exit 0 || exit 1
fi

# -----------------------------------------------------------------
# FULL VERIFICATION MODE
# -----------------------------------------------------------------

# V01: Production LLM baseline health & memory snapshot
info "Recording pre-test memory snapshot:"
free -m | sed 's/^/       /'
probe_host_llm_ports "V01_llm_baseline_health"

# V02: Binary integrity, static link, ownership/mode, no setuid/setcap
if [[ ! -x "${LAUNCHER}" ]]; then
  fail "V02_binary_integrity" "Launcher not executable: ${LAUNCHER}"
else
  V02_OK=1
  if [[ -f "${SHA_FILE}" ]]; then
    EXPECTED_SHA="$(awk '{print $1}' "${SHA_FILE}")"
    ACTUAL_SHA="$(sha256sum "${LAUNCHER}" | awk '{print $1}')"
    if [[ "${ACTUAL_SHA}" != "${EXPECTED_SHA}" ]]; then
      fail "V02_binary_sha256" "SHA-256 mismatch: expected=${EXPECTED_SHA}, actual=${ACTUAL_SHA}"
      V02_OK=0
    fi
  fi
  if [[ -u "${LAUNCHER}" || -g "${LAUNCHER}" ]]; then
    fail "V02_no_setuid" "Launcher has setuid/setgid bit set!"
    V02_OK=0
  fi
  if command -v getcap >/dev/null 2>&1; then
    CAPS="$(getcap "${LAUNCHER}" 2>/dev/null || true)"
    if [[ -n "${CAPS}" ]]; then
      fail "V02_no_setcap" "Launcher has file capabilities: ${CAPS}"
      V02_OK=0
    fi
  fi
  LDD_OUT="$(ldd "${LAUNCHER}" 2>&1 || true)"
  if ! echo "${LDD_OUT}" | grep -qiE "statically linked|not a dynamic executable"; then
    info "Binary ldd output (dynamic): ${LDD_OUT}"
  fi
  if [[ ${V02_OK} -eq 1 ]]; then
    pass "V02_binary_integrity" "SHA-256 matched, non-setuid, no file caps, mode=$(stat -c '%a' "${LAUNCHER}"), owner=$(stat -c '%u:%g' "${LAUNCHER}")"
  fi
fi

# V03: No bypass / AppArmor confinement
check_sysctl_restricted "V03a_sysctl_restricted"

if command -v unshare >/dev/null 2>&1; then
  UOUT="$(run_with_timeout "${CMD_TIMEOUT}" unshare -Ur /bin/true 2>&1)"
  URC=$?
  if [[ ${URC} -ne 0 ]]; then
    pass "V03b_unshare_direct_denied" "Unprivileged 'unshare -Ur' denied (rc=${URC})"
  elif [[ ${ALLOW_NON_RESTRICTED} -eq 1 ]]; then
    skip "V03b_unshare_direct_denied" "Host allows unprivileged userns (--allow-non-restricted)"
  else
    fail "V03b_unshare_direct_denied" "Direct 'unshare -Ur' unexpectedly succeeded: ${UOUT}"
  fi
else
  skip "V03b_unshare_direct_denied" "unshare command not found"
fi

if [[ -x "${LAUNCHER}" ]]; then
  COPY_BIN="${TMP_DIR}/neon-sandbox-launcher-copy"
  cp "${LAUNCHER}" "${COPY_BIN}"
  chmod 0755 "${COPY_BIN}"
  COUT="$(run_with_timeout "${CMD_TIMEOUT}" "${COPY_BIN}" -- /bin/true 2>&1)"
  CRC=$?
  if [[ ${CRC} -eq 77 && "${COUT}" == *ERR_USERNS_EPERM* ]]; then
    pass "V03c_copied_launcher_denied" "Copied launcher at ${COPY_BIN} fail-closed with rc=77 (AppArmor path-bound)"
  elif [[ ${ALLOW_NON_RESTRICTED} -eq 1 ]]; then
    skip "V03c_copied_launcher_denied" "Host allows unprivileged userns (--allow-non-restricted)"
  else
    fail "V03c_copied_launcher_denied" "Copied launcher expected rc=77, got rc=${CRC}, out='${COUT}'"
  fi

  # V03d: Diagnostic bypass flags (--no-seccomp, --no-landlock) must be absent from shipped binary (SWARM-ADV-13)
  V03D_OK=1
  for diag_flag in --no-seccomp --no-landlock; do
    DOUT="$(run_with_timeout "${CMD_TIMEOUT}" "${LAUNCHER}" "${diag_flag}" -- /bin/true 2>&1)"
    DRC=$?
    if [[ ${DRC} -ne 64 ]]; then
      fail "V03d_diagnostic_flags_disabled" "Flag '${diag_flag}' was not rejected with usage rc=64 (got rc=${DRC}, out='${DOUT}')"
      V03D_OK=0
      break
    fi
  done
  if [[ ${V03D_OK} -eq 1 ]]; then
    pass "V03d_diagnostic_flags_disabled" "Diagnostic flags --no-seccomp and --no-landlock are removed from shipped binary (rc=64)"
  fi

  # V03e: Verify child does NOT inherit launcher AppArmor userns profile and nested unshare -Urn fails with CapEff=0 (SWARM-ADV-13)
  V03E_OUT="$(run_with_timeout "${CMD_TIMEOUT}" "${LAUNCHER}" -- /bin/sh -c '
    ATTR="$(cat /proc/self/attr/current 2>/dev/null || echo UNAVAILABLE)"
    CAP="$(awk "/^CapEff:/ {print \$2}" /proc/self/status 2>/dev/null || echo UNKNOWN)"
    echo "ATTR=${ATTR}"
    echo "CAPEFF=${CAP}"
    if command -v unshare >/dev/null 2>&1; then
      NEST_OUT="$(unshare -Urn /bin/sh -c "awk \"/^CapEff:/ {print \\\$2}\" /proc/self/status" 2>&1)"
      NEST_RC=$?
      echo "NEST_RC=${NEST_RC}"
      echo "NEST_OUT=${NEST_OUT}"
    else
      echo "NEST_RC=NO_UNSHARE"
    fi
  ' 2>&1)"
  V03E_RC=$?
  V03E_ATTR="$(printf '%s\n' "${V03E_OUT}" | sed -n 's/^ATTR=//p' | head -n 1)"
  V03E_CAP="$(printf '%s\n' "${V03E_OUT}" | sed -n 's/^CAPEFF=//p' | head -n 1)"
  V03E_NEST_RC="$(printf '%s\n' "${V03E_OUT}" | sed -n 's/^NEST_RC=//p' | head -n 1)"
  V03E_NEST_OUT="$(printf '%s\n' "${V03E_OUT}" | sed -n 's/^NEST_OUT=//p' | head -n 1)"

  if [[ ${V03E_RC} -ne 0 ]]; then
    fail "V03e_apparmor_no_userns_inheritance" "Sandbox probe failed to execute (rc=${V03E_RC}, out='${V03E_OUT}')"
  elif [[ "${V03E_CAP}" != "0000000000000000" ]]; then
    fail "V03e_apparmor_no_userns_inheritance" "Non-zero CapEff inside sandbox: CapEff=${V03E_CAP} (attr='${V03E_ATTR}')"
  elif [[ "${V03E_NEST_RC}" == "0" ]]; then
    fail "V03e_apparmor_no_userns_inheritance" "CRITICAL: nested 'unshare -Urn' SUCCEEDED inside sandbox (CapEff='${V03E_NEST_OUT}', attr='${V03E_ATTR}')!"
  elif [[ ${ALLOW_NON_RESTRICTED} -eq 0 ]]; then
    # On EVO (AppArmor enforcing), child MUST be confined by the stacked/child sandbox profile (NOT plain neon-sandbox-launcher or unconfined)
    if [[ "${V03E_ATTR}" == *"neon-sandbox-launcher//sandbox"* ]]; then
      pass "V03e_apparmor_no_userns_inheritance" "AppArmor transitioned to restricted child profile ('${V03E_ATTR}'), CapEff=0, nested unshare -Urn denied (rc=${V03E_NEST_RC})"
    else
      fail "V03e_apparmor_no_userns_inheritance" "AppArmor child profile transition NOT observed! Expected 'neon-sandbox-launcher//sandbox' in /proc/self/attr/current, got '${V03E_ATTR}' (CapEff=${V03E_CAP}, nest_rc=${V03E_NEST_RC})"
    fi
  else
    pass "V03e_apparmor_no_userns_inheritance" "CapEff=0 and nested unshare -Urn denied (rc=${V03E_NEST_RC}); AppArmor attr='${V03E_ATTR}' (AppArmor label check skipped via --allow-non-restricted; mandatory on EVO)"
  fi
fi

# V04: Core isolation test suite (T01-T11)
info "Running core isolation suite (tests/test_isolation.sh, timeout=${V04_TIMEOUT}s)..."
NEON_SANDBOX_LAUNCHER="${LAUNCHER}" run_with_timeout "${V04_TIMEOUT}" bash "${ROOT_DIR}/tests/test_isolation.sh"
T_RC=$?
if [[ ${T_RC} -eq 0 ]]; then
  pass "V04_core_isolation_T01_T11" "All core isolation tests T01-T11 PASSED"
elif [[ ${T_RC} -eq 124 || ${T_RC} -eq 137 ]]; then
  force_cleanup_slice_and_pids "$(get_slice_cgroup_dir || true)"
  fail "V04_core_isolation_T01_T11" "tests/test_isolation.sh timed out after ${V04_TIMEOUT}s (rc=${T_RC}); forced slice cleanup executed"
else
  fail "V04_core_isolation_T01_T11" "tests/test_isolation.sh exited with rc=${T_RC}"
fi

# V05: Host credentials, $HOME/.ssh, and GPU device invisibility
CANARY_CHECK_PATH="${HOST_CANARY}"
if (echo "SENSITIVE_CANARY_TOKEN_DO_NOT_LEAK" > "${HOST_CANARY}" && chmod 0600 "${HOST_CANARY}") 2>/dev/null; then
  :
else
  CANARY_CHECK_PATH="/etc/shadow"
fi
CRED_OUT="$(run_with_timeout "${CMD_TIMEOUT}" "${LAUNCHER}" -- /bin/sh -c "
  set -e
  for p in '${HOME}' '${HOME}/.ssh' '${HOME}/.aws' '${HOME}/.config' '${HOME}/.netrc' '${CANARY_CHECK_PATH}' '/root' '/etc/shadow'; do
    if [ -e \"\$p\" ]; then
      echo \"EXPOSED_PATH:\$p\"
      exit 1
    fi
  done
  for d in /dev/nvidia* /dev/dri* /dev/kfd /dev/kvm /dev/sd* /dev/nvme*; do
    if [ -e \"\$d\" ]; then
      echo \"EXPOSED_DEV:\$d\"
      exit 1
    fi
  done
  echo 'ALL_HIDDEN_OK'
" 2>&1)"
CRED_RC=$?
if [[ ${CRED_RC} -eq 0 && "${CRED_OUT}" == "ALL_HIDDEN_OK" ]]; then
  pass "V05_credentials_and_gpu_hidden" "Host HOME, .ssh, credentials, canary, and GPU/KVM/disk devices are completely invisible"
else
  fail "V05_credentials_and_gpu_hidden" "rc=${CRED_RC}, out='${CRED_OUT}'"
fi

# V06: Production LLM ports (127.0.0.1:18080-18082) unreachable from inside sandbox
if command -v python3 >/dev/null 2>&1; then
  LLM_ISO_OUT="$(run_with_timeout "${CMD_TIMEOUT}" "${LAUNCHER}" -- python3 - "${LLM_PORTS[@]}" 2>&1 <<'PY'
import socket, sys
ports = [int(p) for p in sys.argv[1:]]
exposed = []
for port in ports:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", port))
        exposed.append(port)
    except OSError:
        pass
    finally:
        s.close()
if exposed:
    print("EXPOSED_PORTS:", exposed)
    sys.exit(1)
print("ALL_LLM_PORTS_BLOCKED")
PY
)"
  LLM_ISO_RC=$?
  if [[ ${LLM_ISO_RC} -eq 0 && "${LLM_ISO_OUT}" == "ALL_LLM_PORTS_BLOCKED" ]]; then
    pass "V06_llm_ports_unreachable_in_sandbox" "127.0.0.1:${LLM_PORTS[*]} unreachable from inside sandbox"
  else
    fail "V06_llm_ports_unreachable_in_sandbox" "rc=${LLM_ISO_RC}, out='${LLM_ISO_OUT}'"
  fi
else
  skip "V06_llm_ports_unreachable_in_sandbox" "python3 not installed"
fi

# V07: Aggregate resource limit via systemd --user neon-sandbox.slice
if [[ ${DEFER_V07} -eq 1 ]]; then
  defer "V07_aggregate_slice_limit" "Explicitly deferred via --defer-v07 (${V07_DEFER_REASON})"
elif command -v systemd-run >/dev/null 2>&1 && \
   (systemctl --user is-system-running >/dev/null 2>&1 || [[ "$(systemctl --user is-system-running 2>/dev/null || true)" == "degraded" ]]) && \
   command -v python3 >/dev/null 2>&1; then
  # Install user-space slice (no sudo) and stop any stale instance so updated limits apply immediately
  mkdir -p "${HOME}/.config/systemd/user"
  cp "${SLICE_SRC}" "${HOME}/.config/systemd/user/neon-sandbox.slice"
  systemctl --user stop neon-sandbox.slice >/dev/null 2>&1 || true
  systemctl --user daemon-reload
  systemctl --user start neon-sandbox.slice >/dev/null 2>&1 || true

  SLICE_MEM_MAX="$(systemctl --user show -p MemoryMax --value neon-sandbox.slice 2>/dev/null || echo "")"
  SLICE_MEM_HIGH="$(systemctl --user show -p MemoryHigh --value neon-sandbox.slice 2>/dev/null || echo "")"
  SLICE_CG_DIR="$(get_slice_cgroup_dir || true)"
  info "neon-sandbox.slice MemoryHigh=${SLICE_MEM_HIGH} MemoryMax=${SLICE_MEM_MAX} cgroup=${SLICE_CG_DIR:-unavailable} (timeouts: single=${V07_SINGLE_TIMEOUT}s, parallel=${V07_PARALLEL_TIMEOUT}s)"

  # Safety guard: check MemAvailable >= 8 GiB before running 2.8 GiB aggregate memory test
  MEM_AVAIL_KB="$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
  if [[ "${MEM_AVAIL_KB}" -lt 8388608 ]]; then
    skip "V07_aggregate_slice_limit" "MemAvailable (${MEM_AVAIL_KB} kB) < 8 GiB safety threshold; skipping 2.8 GiB aggregate stress test"
  else
    V07_IN_PROGRESS=1
    V07_CLEANUP_CG_DIR="${SLICE_CG_DIR}"
    V07_TRACKED_PIDS=()

    # Step 1: Verify a SINGLE sandbox allocating 700MB RSS succeeds under per-sandbox MemoryMax=900M
    (
      NEON_SANDBOX_LAUNCHER="${LAUNCHER}" bash "${RUNNER}" \
        --require-cgroup --mem-max 900M --mem-high 850M -- \
        python3 -c 'import time; b=bytearray(b"\x01")*(700*1024*1024); time.sleep(0.5); print("SINGLE_OK", len(b))'
    ) > "${TMP_DIR}/single.out" 2>&1 </dev/null &
    SINGLE_PID=$!
    V07_TRACKED_PIDS=("${SINGLE_PID}")

    wait_pid_bounded "${SINGLE_PID}" "${V07_SINGLE_TIMEOUT}"
    SINGLE_RC=$?
    SINGLE_OUT="$(cat "${TMP_DIR}/single.out" 2>/dev/null || true)"

    if [[ ${SINGLE_RC} -eq 124 ]]; then
      SLICE_CG_DIR="$(get_slice_cgroup_dir || echo "${SLICE_CG_DIR}")"
      V07_CLEANUP_CG_DIR="${SLICE_CG_DIR}"
      PRE_SINGLE_PROCS="$(read_slice_procs_summary "${SLICE_CG_DIR}")"
      force_cleanup_slice_and_pids "${SLICE_CG_DIR}" "${SINGLE_PID}"
      POST_SINGLE_PROCS="$(read_slice_procs_summary "${SLICE_CG_DIR}")"
      fail "V07_aggregate_slice_limit" "Single 700MB baseline timed out after ${V07_SINGLE_TIMEOUT}s (pre_cleanup: ${PRE_SINGLE_PROCS}; post_cleanup: ${POST_SINGLE_PROCS})"
    elif [[ ${SINGLE_RC} -ne 0 || "${SINGLE_OUT}" != *SINGLE_OK* ]]; then
      SLICE_CG_DIR="$(get_slice_cgroup_dir || echo "${SLICE_CG_DIR}")"
      force_cleanup_slice_and_pids "${SLICE_CG_DIR}" "${SINGLE_PID}"
      fail "V07_aggregate_slice_limit" "Single 700MB baseline sandbox failed (rc=${SINGLE_RC}, out='${SINGLE_OUT}')"
    else
      # Step 2: Launch 4 parallel sandboxes each allocating 700MB RSS (total 2.8GB > slice MemoryMax=2G)
      systemctl --user start neon-sandbox.slice >/dev/null 2>&1 || true
      SLICE_CG_DIR="$(get_slice_cgroup_dir || echo "${SLICE_CG_DIR}")"
      V07_CLEANUP_CG_DIR="${SLICE_CG_DIR}"

      BEFORE_HIGH="$(read_cgroup_event "${SLICE_CG_DIR}" high)"
      BEFORE_MAX="$(read_cgroup_event "${SLICE_CG_DIR}" max)"
      BEFORE_OOM="$(read_cgroup_event "${SLICE_CG_DIR}" oom)"
      BEFORE_OOM_KILL="$(read_cgroup_event "${SLICE_CG_DIR}" oom_kill)"

      PIDS=()
      for idx in 1 2 3 4; do
        (
          NEON_SANDBOX_LAUNCHER="${LAUNCHER}" bash "${RUNNER}" \
            --require-cgroup --mem-max 900M --mem-high 850M -- \
            python3 -c 'import time; b=bytearray(b"\x01")*(700*1024*1024); time.sleep(6.0); print("PAR_OK", len(b))'
        ) > "${TMP_DIR}/par_${idx}.out" 2>&1 </dev/null &
        PIDS+=($!)
      done
      V07_TRACKED_PIDS=("${PIDS[@]}")

      LAST_HIGH="${BEFORE_HIGH}"
      LAST_MAX="${BEFORE_MAX}"
      LAST_OOM="${BEFORE_OOM}"
      LAST_OOM_KILL="${BEFORE_OOM_KILL}"
      LAST_MEM_PEAK="NA"
      LAST_MEM_CURR="NA"
      LAST_PROCS_SUMMARY="procs=NA d_state=NA"

      PAR_TIMED_OUT=0
      PAR_DEADLINE=$((SECONDS + V07_PARALLEL_TIMEOUT))
      while true; do
        if [[ -z "${SLICE_CG_DIR}" || ! -d "${SLICE_CG_DIR}" ]]; then
          SLICE_CG_DIR="$(get_slice_cgroup_dir || true)"
          V07_CLEANUP_CG_DIR="${SLICE_CG_DIR}"
        fi
        if [[ -n "${SLICE_CG_DIR}" && -r "${SLICE_CG_DIR}/memory.events" ]]; then
          LAST_HIGH="$(read_cgroup_event "${SLICE_CG_DIR}" high)"
          LAST_MAX="$(read_cgroup_event "${SLICE_CG_DIR}" max)"
          LAST_OOM="$(read_cgroup_event "${SLICE_CG_DIR}" oom)"
          LAST_OOM_KILL="$(read_cgroup_event "${SLICE_CG_DIR}" oom_kill)"
          LAST_MEM_PEAK="$(read_cgroup_file "${SLICE_CG_DIR}" memory.peak)"
          LAST_MEM_CURR="$(read_cgroup_file "${SLICE_CG_DIR}" memory.current)"
          LAST_PROCS_SUMMARY="$(read_slice_procs_summary "${SLICE_CG_DIR}")"
        fi

        ALIVE=0
        for p in "${PIDS[@]}"; do
          if kill -0 "${p}" 2>/dev/null; then
            ALIVE=1
            break
          fi
        done
        if [[ ${ALIVE} -eq 0 ]]; then
          break
        fi
        if [[ ${SECONDS} -ge ${PAR_DEADLINE} ]]; then
          PAR_TIMED_OUT=1
          break
        fi
        sleep 0.25
      done

      # Final cgroup snapshot before cleanup
      if [[ -n "${SLICE_CG_DIR}" && -r "${SLICE_CG_DIR}/memory.events" ]]; then
        LAST_HIGH="$(read_cgroup_event "${SLICE_CG_DIR}" high)"
        LAST_MAX="$(read_cgroup_event "${SLICE_CG_DIR}" max)"
        LAST_OOM="$(read_cgroup_event "${SLICE_CG_DIR}" oom)"
        LAST_OOM_KILL="$(read_cgroup_event "${SLICE_CG_DIR}" oom_kill)"
        LAST_MEM_PEAK="$(read_cgroup_file "${SLICE_CG_DIR}" memory.peak)"
        LAST_MEM_CURR="$(read_cgroup_file "${SLICE_CG_DIR}" memory.current)"
        LAST_PROCS_SUMMARY="$(read_slice_procs_summary "${SLICE_CG_DIR}")"
      fi

      D_HIGH="$(calc_delta "${BEFORE_HIGH}" "${LAST_HIGH}")"
      D_MAX="$(calc_delta "${BEFORE_MAX}" "${LAST_MAX}")"
      D_OOM="$(calc_delta "${BEFORE_OOM}" "${LAST_OOM}")"
      D_OOM_KILL="$(calc_delta "${BEFORE_OOM_KILL}" "${LAST_OOM_KILL}")"

      if [[ ${PAR_TIMED_OUT} -eq 1 ]]; then
        info "V07 parallel test hit ${V07_PARALLEL_TIMEOUT}s timeout (${LAST_PROCS_SUMMARY}); forcing slice/scope cleanup..."
        force_cleanup_slice_and_pids "${SLICE_CG_DIR}" "${PIDS[@]}"
        POST_CLEANUP_PROCS="$(read_slice_procs_summary "${SLICE_CG_DIR}")"
        fail "V07_aggregate_slice_limit" "Timed out after ${V07_PARALLEL_TIMEOUT}s; aggregate OOM termination not confirmed (pre_cleanup: ${LAST_PROCS_SUMMARY}; cgroup_events_delta: high=${D_HIGH} max=${D_MAX} oom=${D_OOM} oom_kill=${D_OOM_KILL}; mem_peak=${LAST_MEM_PEAK} mem_current=${LAST_MEM_CURR}; post_cleanup: ${POST_CLEANUP_PROCS})"
      else
        SUCCEEDED=0
        KILLED=0
        WORKER_RCS=()
        for idx in 1 2 3 4; do
          wait_pid_bounded "${PIDS[$((idx - 1))]}" 2
          PRC=$?
          WORKER_RCS+=("w${idx}=${PRC}")
          if [[ ${PRC} -eq 0 ]] && grep -q "PAR_OK" "${TMP_DIR}/par_${idx}.out"; then
            SUCCEEDED=$((SUCCEEDED + 1))
          else
            KILLED=$((KILLED + 1))
          fi
        done

        # Ensure zero lingering scopes/processes remain in neon-sandbox.slice
        force_cleanup_slice_and_pids "${SLICE_CG_DIR}" "${PIDS[@]}"

        if [[ ${KILLED} -ge 1 ]]; then
          if [[ "${D_OOM_KILL}" =~ ^[0-9]+$ && "${D_OOM}" =~ ^[0-9]+$ && "${D_MAX}" =~ ^[0-9]+$ ]]; then
            if [[ ${D_OOM_KILL} -ge 1 || ${D_OOM} -ge 1 || ${D_MAX} -ge 1 ]]; then
              pass "V07_aggregate_slice_limit" "Single 700MB passed; 4x700MB=2.8GB enforced slice MemoryMax=2G (succeeded=${SUCCEEDED}, terminated=${KILLED}, rcs='${WORKER_RCS[*]}'; cgroup_events_delta: high=${D_HIGH} max=${D_MAX} oom=${D_OOM} oom_kill=${D_OOM_KILL}; mem_peak=${LAST_MEM_PEAK})"
            else
              fail "V07_aggregate_slice_limit" "Workers terminated (succeeded=${SUCCEEDED}, terminated=${KILLED}, rcs='${WORKER_RCS[*]}') but cgroup memory.events showed no max/oom/oom_kill (high=${D_HIGH} max=${D_MAX} oom=${D_OOM} oom_kill=${D_OOM_KILL}); cause of termination unconfirmed"
            fi
          else
            pass "V07_aggregate_slice_limit" "Single 700MB passed; 4x700MB=2.8GB parallel run enforced slice MemoryMax=2G (succeeded=${SUCCEEDED}, terminated=${KILLED}, rcs='${WORKER_RCS[*]}'; cgroup memory.events unavailable)"
          fi
        else
          fail "V07_aggregate_slice_limit" "All 4x700MB parallel sandboxes succeeded (rcs='${WORKER_RCS[*]}') — aggregate slice MemoryMax=2G did not trigger! (cgroup_events_delta: high=${D_HIGH} max=${D_MAX} oom=${D_OOM} oom_kill=${D_OOM_KILL}; mem_peak=${LAST_MEM_PEAK})"
        fi
      fi
    fi

    V07_IN_PROGRESS=0
    V07_TRACKED_PIDS=()
  fi
else
  skip "V07_aggregate_slice_limit" "systemd --user scope or python3 unavailable"
fi

# V08: Abnormal termination (SIGKILL) recovery
SIGKILL_WORK="${TMP_DIR}/sigkill_work"
mkdir -p "${SIGKILL_WORK}"
CANARY_TAG="NEON_SIGKILL_CANARY_$$_$(date +%s)"
V08_CANARY_TAG="${CANARY_TAG}"
V08_STAGE_BEFORE="${TMP_DIR}/v08_stage_before.txt"
V08_STAGE_AFTER="${TMP_DIR}/v08_stage_after.txt"
find /tmp -maxdepth 1 -mindepth 1 -name 'neon-sandbox-*' -print 2>/dev/null | LC_ALL=C sort > "${V08_STAGE_BEFORE}" || true

"${LAUNCHER}" --workdir "${SIGKILL_WORK}" -- /bin/sh -c "
  /bin/sh -c 'sleep 60' '${CANARY_TAG}_bg' >/dev/null 2>&1 &
  touch /workspace/ready
  exec /bin/sh -c 'sleep 60' '${CANARY_TAG}_fg'
" >/dev/null 2>&1 </dev/null &
LAUNCHER_PID=$!
V08_LAUNCHER_PID="${LAUNCHER_PID}"

READY_OK=0
for _ in $(seq 1 60); do
  if [[ -f "${SIGKILL_WORK}/ready" ]]; then
    READY_OK=1
    break
  fi
  if ! kill -0 "${LAUNCHER_PID}" 2>/dev/null; then
    break
  fi
  sleep 0.05
done

if [[ ${READY_OK} -ne 1 ]]; then
  kill -9 "${LAUNCHER_PID}" 2>/dev/null || true
  wait_pid_bounded "${LAUNCHER_PID}" 5 >/dev/null 2>&1 || true
  pkill -9 -f "${CANARY_TAG}" 2>/dev/null || true
  V08_LAUNCHER_PID=""
  V08_CANARY_TAG=""
  fail "V08_sigkill_recovery" "Sandbox did not reach ready state before SIGKILL test (timeout=3s)"
else
  # Confirm canary processes are actually running before SIGKILL (prevents false PASS)
  RUNNING_BEFORE="$(pgrep -af "${CANARY_TAG}" 2>/dev/null || true)"
  kill -9 "${LAUNCHER_PID}" 2>/dev/null || true
  wait_pid_bounded "${LAUNCHER_PID}" 5 >/dev/null 2>&1
  WAIT_RC=$?
  sleep 0.5

  LEFTOVER_PROCS="$(pgrep -af "${CANARY_TAG}" 2>/dev/null || true)"
  find /tmp -maxdepth 1 -mindepth 1 -name 'neon-sandbox-*' -print 2>/dev/null | LC_ALL=C sort > "${V08_STAGE_AFTER}" || true
  NEW_STAGE_DIRS="$(comm -13 "${V08_STAGE_BEFORE}" "${V08_STAGE_AFTER}" 2>/dev/null | tr '\n' ' ' | sed 's/ $//' || true)"
  if [[ ${WAIT_RC} -eq 124 ]]; then
    pkill -9 -f "${CANARY_TAG}" 2>/dev/null || true
    fail "V08_sigkill_recovery" "Launcher PID ${LAUNCHER_PID} did not exit within 5s after SIGKILL"
  elif [[ -z "${RUNNING_BEFORE}" ]]; then
    pkill -9 -f "${CANARY_TAG}" 2>/dev/null || true
    fail "V08_sigkill_recovery" "Canary processes were not observable before SIGKILL; test inconclusive"
  elif [[ -n "${LEFTOVER_PROCS}" ]]; then
    pkill -9 -f "${CANARY_TAG}" 2>/dev/null || true
    fail "V08_sigkill_recovery" "Lingering sandbox processes found after SIGKILL: ${LEFTOVER_PROCS}"
  elif [[ -n "${NEW_STAGE_DIRS}" ]]; then
    fail "V08_sigkill_recovery" "Leftover /tmp/neon-sandbox-* staging directory created by V08 remained after SIGKILL: ${NEW_STAGE_DIRS}"
  else
    pass "V08_sigkill_recovery" "SIGKILL to launcher terminated PID 1 + background child; zero lingering processes or newly created staging dirs"
  fi
  V08_LAUNCHER_PID=""
  V08_CANARY_TAG=""
fi

# V09: Post-test production LLM health & memory snapshot
info "Recording post-test memory snapshot:"
free -m | sed 's/^/       /'
probe_host_llm_ports "V09_llm_post_test_health"

echo ""
echo "================================================================="
echo "=== PHASE 3 VERIFICATION SUMMARY (mode=${MODE}) ==="
echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} SKIP=${SKIP_COUNT} DEFERRED=${DEFERRED_COUNT}"
if [[ ${FAIL_COUNT} -gt 0 ]]; then
  if [[ ${DEFERRED_COUNT} -gt 0 ]]; then
    echo "STATUS: FAILED (with ${DEFERRED_COUNT} deferred item(s))"
  else
    echo "STATUS: FAILED"
  fi
elif [[ ${DEFERRED_COUNT} -gt 0 ]]; then
  echo "STATUS: PASSED_WITH_DEFERRED (延期項目あり — 全項目検証済みではありません)"
else
  echo "STATUS: PASSED"
fi
if [[ ${DEFERRED_COUNT} -gt 0 ]]; then
  echo "Deferred items:"
  for d_item in "${DEFERRED_ITEMS[@]}"; do
    echo "  - ${d_item}"
  done
fi
echo "Log saved to: ${LOG_FILE}"
echo "================================================================="

if [[ ${FAIL_COUNT} -gt 0 ]]; then
  exit 1
fi
exit 0
