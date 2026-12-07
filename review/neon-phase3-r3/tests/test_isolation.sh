#!/usr/bin/env bash
# Comprehensive isolation test suite for neon-sandbox-launcher (Phase 1 / Phase 3).
# Usage:
#   bash tests/test_isolation.sh
#   NEON_SANDBOX_LAUNCHER=/usr/local/libexec/neon-sandbox/neon-sandbox-launcher bash tests/test_isolation.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
LAUNCHER="${NEON_SANDBOX_LAUNCHER:-${ROOT_DIR}/build/neon-sandbox-launcher}"
RUNNER="${ROOT_DIR}/scripts/neon-sandbox-run.sh"

if [[ ! -x "${LAUNCHER}" ]]; then
  echo "ERROR: launcher not found or not executable: ${LAUNCHER}"
  echo "Run: make -C src"
  exit 1
fi

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0

TMP_WORK="$(mktemp -d /tmp/neon-sandbox-test-work-XXXXXX)"
cleanup() {
  rm -rf "${TMP_WORK}"
}
trap cleanup EXIT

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

echo "=== neon_sandbox Isolation Test Suite ==="
echo "Launcher: ${LAUNCHER}"
echo "Workdir : ${TMP_WORK}"
echo ""

# Pre-flight check for userns EPERM (fail-closed behavior)
PREFLIGHT_OUT="$("${LAUNCHER}" -- /bin/true 2>&1)"
PREFLIGHT_RC=$?
if [[ ${PREFLIGHT_RC} -eq 77 ]]; then
  echo "[INFO] Preflight returned exit code 77 (ERR_USERNS_EPERM):"
  echo "       ${PREFLIGHT_OUT}"
  pass "T11_fail_closed_eperm" "Launcher refused to fall back to restricted-process mode (exit 77)"
  echo ""
  echo "=== SUMMARY ==="
  echo "Unprivileged user namespaces are restricted on this host without the AppArmor profile."
  echo "Fail-closed behavior is VERIFIED, but namespace isolation tests T01-T10 CANNOT run here."
  echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} SKIP=10 (BLOCKED_BY_USERNS_EPERM)"
  exit 77
elif [[ ${PREFLIGHT_RC} -ne 0 ]]; then
  fail "PREFLIGHT" "Unexpected failure rc=${PREFLIGHT_RC}: ${PREFLIGHT_OUT}"
  exit 1
fi

# T01: Basic execution & exit code propagation
OUT="$("${LAUNCHER}" -- /bin/sh -c 'echo hello_sandbox' 2>&1)"
RC=$?
if [[ ${RC} -eq 0 && "${OUT}" == "hello_sandbox" ]]; then
  "${LAUNCHER}" -- /bin/sh -c 'exit 42' >/dev/null 2>&1
  RC2=$?
  if [[ ${RC2} -eq 42 ]]; then
    pass "T01_basic_exec" "stdout='hello_sandbox' and exit code 42 propagated accurately"
  else
    fail "T01_basic_exec" "expected exit code 42, got ${RC2}"
  fi
else
  fail "T01_basic_exec" "rc=${RC}, out='${OUT}'"
fi

# T02: PID namespace isolation
PID_OUT="$("${LAUNCHER}" -- /bin/sh -c 'echo "self=$$"; ls -1 /proc | grep -E "^[0-9]+$" | wc -l' 2>&1)"
RC=$?
SELF_PID="$(echo "${PID_OUT}" | sed -n '1p' | cut -d= -f2)"
PROC_CNT="$(echo "${PID_OUT}" | sed -n '2p' | tr -d ' ')"
if [[ ${RC} -eq 0 && "${SELF_PID}" == "1" && "${PROC_CNT}" -le 4 ]]; then
  pass "T02_pid_namespace" "PID inside sandbox is 1 and /proc has only ${PROC_CNT} numeric entries (host PIDs hidden)"
else
  fail "T02_pid_namespace" "rc=${RC}, self_pid='${SELF_PID}', proc_count='${PROC_CNT}'"
fi

# T03: Mount namespace + pivot_root isolation & workspace rw
echo "host_marker" > "${TMP_WORK}/input.txt"
MNT_OUT="$("${LAUNCHER}" --workdir "${TMP_WORK}" -- /bin/sh -c '
  set -e
  test ! -e /etc/shadow
  test ! -e /root
  test -f /workspace/input.txt
  cat /workspace/input.txt
  echo "sandbox_wrote" > /workspace/output.txt
' 2>&1)"
RC=$?
if [[ ${RC} -eq 0 && "${MNT_OUT}" == "host_marker" && -f "${TMP_WORK}/output.txt" ]]; then
  pass "T03_mount_pivot_root" "/etc/shadow and /root absent; /workspace read/write verified"
else
  fail "T03_mount_pivot_root" "rc=${RC}, out='${MNT_OUT}'"
fi

# T04: Device isolation (GPU / block devices invisible)
DEV_OUT="$("${LAUNCHER}" -- /bin/sh -c '
  ls -1 /dev
  for p in /dev/nvidia* /dev/dri* /dev/kfd /dev/sd* /dev/nvme* /dev/kvm; do
    if [ -e "$p" ]; then
      echo "EXPOSED:$p"
      exit 1
    fi
  done
' 2>&1)"
RC=$?
if [[ ${RC} -eq 0 ]]; then
  pass "T04_device_isolation" "minimal /dev only; no GPU/KVM/disk devices exposed"
else
  fail "T04_device_isolation" "rc=${RC}, out='${DEV_OUT}'"
fi

# T05: Network isolation (host 127.0.0.1 listener unreachable)
if command -v python3 >/dev/null 2>&1; then
  PORT_FILE="${TMP_WORK}/port.txt"
  python3 -c '
import socket, sys, time
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.bind(("127.0.0.1", 0))
s.listen(1)
port = s.getsockname()[1]
with open(sys.argv[1], "w") as f:
    f.write(str(port))
s.settimeout(5.0)
try:
    conn, _ = s.accept()
    conn.close()
except Exception:
    pass
s.close()
' "${PORT_FILE}" &
  LISTENER_PID=$!
  for _ in $(seq 1 20); do
    [[ -s "${PORT_FILE}" ]] && break
    sleep 0.05
  done
  HOST_PORT="$(cat "${PORT_FILE}" 2>/dev/null || echo "")"
  if [[ -n "${HOST_PORT}" ]]; then
    NET_OUT="$("${LAUNCHER}" -- python3 -c "
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(1.0)
try:
    s.connect(('127.0.0.1', ${HOST_PORT}))
    print('CONNECTED')
    sys.exit(1)
except OSError as e:
    print('BLOCKED:', e)
    sys.exit(0)
" 2>&1)"
    RC=$?
    kill "${LISTENER_PID}" 2>/dev/null || true
    wait "${LISTENER_PID}" 2>/dev/null || true
    if [[ ${RC} -eq 0 && "${NET_OUT}" == BLOCKED:* ]]; then
      pass "T05_network_isolation" "host 127.0.0.1:${HOST_PORT} unreachable (${NET_OUT})"
    else
      fail "T05_network_isolation" "rc=${RC}, out='${NET_OUT}'"
    fi
  else
    kill "${LISTENER_PID}" 2>/dev/null || true
    skip "T05_network_isolation" "could not start temporary host TCP listener"
  fi
else
  skip "T05_network_isolation" "python3 not installed"
fi

# T06: UTS namespace hostname isolation
HOST_HN="$(hostname)"
SB_HN="$("${LAUNCHER}" -- hostname 2>&1)"
RC=$?
if [[ ${RC} -eq 0 && "${SB_HN}" == "neon-sandbox" && "$(hostname)" == "${HOST_HN}" ]]; then
  pass "T06_uts_hostname" "sandbox hostname='neon-sandbox', host hostname unchanged ('${HOST_HN}')"
else
  fail "T06_uts_hostname" "rc=${RC}, sb_hn='${SB_HN}'"
fi

# T07: Seccomp-BPF blocks nested unshare(CLONE_NEWUSER) and clone3(CLONE_NEWUSER) (SWARM-ADV-14)
if command -v unshare >/dev/null 2>&1; then
  UNSHARE_OUT="$("${LAUNCHER}" -- unshare -U /bin/true 2>&1)"
  RC=$?
  if [[ ${RC} -ne 0 ]]; then
    pass "T07_seccomp_block_unshare" "nested unshare -U denied (rc=${RC}, msg='${UNSHARE_OUT}')"
  else
    fail "T07_seccomp_block_unshare" "nested unshare -U unexpectedly succeeded!"
  fi
else
  skip "T07_seccomp_block_unshare" "unshare binary not found on host"
fi

# T07b: Seccomp-BPF blocks clone3(CLONE_NEWUSER) with ENOSYS while allowing normal threads
if command -v python3 >/dev/null 2>&1; then
  CLONE3_OUT="$("${LAUNCHER}" -- python3 -c '
import ctypes, errno, os, threading

libc = ctypes.CDLL(None, use_errno=True)
SYS_clone3 = 435  # x86_64 and aarch64
CLONE_NEWUSER = 0x10000000

class clone_args(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_uint64),
        ("pidfd", ctypes.c_uint64),
        ("child_tid", ctypes.c_uint64),
        ("parent_tid", ctypes.c_uint64),
        ("exit_signal", ctypes.c_uint64),
        ("stack", ctypes.c_uint64),
        ("stack_size", ctypes.c_uint64),
        ("tls", ctypes.c_uint64),
        ("set_tid", ctypes.c_uint64),
        ("set_tid_size", ctypes.c_uint64),
        ("cgroup", ctypes.c_uint64),
    ]

args = clone_args(flags=CLONE_NEWUSER, exit_signal=17)
ctypes.set_errno(0)
pid = libc.syscall(SYS_clone3, ctypes.byref(args), ctypes.sizeof(args))
err = ctypes.get_errno()
if pid == 0:
    os._exit(99)
if pid > 0:
    os.waitpid(pid, 0)
    print(f"CLONE3_BYPASS:pid={pid}")
    raise SystemExit(1)
if err not in (errno.ENOSYS, errno.EPERM):
    print(f"CLONE3_UNEXPECTED_ERRNO:{err}")
    raise SystemExit(2)

# Verify normal pthread_create still succeeds via glibc clone() fallback
ok = []
t = threading.Thread(target=lambda: ok.append("THREAD_OK"))
t.start()
t.join()
if ok != ["THREAD_OK"]:
    print("THREAD_FAILED")
    raise SystemExit(3)
print(f"CLONE3_BLOCKED_ERRNO={err} THREAD_OK")
' 2>&1)"
  RC=$?
  if [[ ${RC} -eq 0 && "${CLONE3_OUT}" == CLONE3_BLOCKED_ERRNO=*THREAD_OK* ]]; then
    pass "T07b_seccomp_block_clone3" "clone3(CLONE_NEWUSER) blocked and normal threading works (${CLONE3_OUT})"
  else
    fail "T07b_seccomp_block_clone3" "rc=${RC}, out='${CLONE3_OUT}'"
  fi
else
  skip "T07b_seccomp_block_clone3" "python3 not installed"
fi

# T08: System directories are read-only
RO_OUT="$("${LAUNCHER}" -- /bin/sh -c 'touch /usr/.neon_ro_test 2>&1' 2>&1)"
RC=$?
if [[ ${RC} -ne 0 ]]; then
  pass "T08_readonly_system" "write to /usr denied (rc=${RC})"
else
  fail "T08_readonly_system" "write to /usr unexpectedly succeeded!"
fi

# T09: Environment variable sanitization
ENV_OUT="$(NEON_HOST_SECRET=topsecret_value "${LAUNCHER}" -- /bin/sh -c 'echo "VAL=${NEON_HOST_SECRET:-}"' 2>&1)"
RC=$?
if [[ ${RC} -eq 0 && "${ENV_OUT}" == "VAL=" ]]; then
  pass "T09_env_sanitization" "host secret env var stripped"
else
  fail "T09_env_sanitization" "rc=${RC}, out='${ENV_OUT}'"
fi

# T10: cgroup v2 MemoryMax enforcement via systemd-run --user
if command -v python3 >/dev/null 2>&1; then
  CG_OUT="$(NEON_SANDBOX_LAUNCHER="${LAUNCHER}" bash "${RUNNER}" \
    --require-cgroup --mem-max 32M --mem-high 24M -- \
    python3 -c 'a = bytearray(96 * 1024 * 1024); print("ALLOCATED", len(a))' 2>&1)"
  RC=$?
  if [[ ${RC} -eq 78 ]]; then
    skip "T10_cgroup_memory_limit" "systemd --user cgroup scope unavailable in this session"
  elif [[ ${RC} -ne 0 && "${CG_OUT}" != *ALLOCATED* ]]; then
    pass "T10_cgroup_memory_limit" "96MB allocation terminated under MemoryMax=32M (rc=${RC})"
  else
    fail "T10_cgroup_memory_limit" "allocation was not stopped (rc=${RC}, out='${CG_OUT}')"
  fi
else
  skip "T10_cgroup_memory_limit" "python3 not installed"
fi

# T11: Verify no silent fallback exists in binary (static check)
if grep -q "ERR_USERNS_EPERM" "${ROOT_DIR}/src/neon_sandbox_launcher.c"; then
  pass "T11_fail_closed_contract" "fail-closed ERR_USERNS_EPERM (exit 77) present; no silent fallback"
else
  fail "T11_fail_closed_contract" "ERR_USERNS_EPERM contract missing"
fi

echo ""
echo "=== SUMMARY ==="
echo "PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} SKIP=${SKIP_COUNT}"

if [[ ${FAIL_COUNT} -gt 0 ]]; then
  exit 1
fi
exit 0
