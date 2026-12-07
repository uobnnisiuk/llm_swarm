#!/usr/bin/env bash
# Benchmark script for neon-sandbox-launcher:
#  1. Startup latency (30 runs direct + 30 runs via systemd-run --user if available)
#  2. Memory footprint (Max RSS via /usr/bin/time -v or Python resource.getrusage)
#  3. Parallel execution behavior (4, 8, 16 concurrent sandboxes + cross-isolation check)
#
# Output: results/benchmark_report.md

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
LAUNCHER="${NEON_SANDBOX_LAUNCHER:-${ROOT_DIR}/build/neon-sandbox-launcher}"
RUNNER="${ROOT_DIR}/scripts/neon-sandbox-run.sh"
RESULTS_DIR="${ROOT_DIR}/results"
REPORT_FILE="${RESULTS_DIR}/benchmark_report.md"

mkdir -p "${RESULTS_DIR}"

if [[ ! -x "${LAUNCHER}" ]]; then
  echo "ERROR: launcher not executable: ${LAUNCHER} (run 'make -C src')" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 is required to run benchmark.sh" >&2
  exit 1
fi

# Preflight check
set +e
PRE_OUT="$("${LAUNCHER}" -- /bin/true 2>&1)"
PRE_RC=$?
set -e

if [[ ${PRE_RC} -eq 77 ]]; then
  cat > "${REPORT_FILE}" <<EOF
# Benchmark Report (Blocked by Host Userns Restriction)

- **Timestamp**: $(date -Iseconds)
- **Host**: $(uname -srm)
- **Launcher**: \`${LAUNCHER}\`
- **Status**: **BLOCKED (exit code 77: ERR_USERNS_EPERM)**

\`\`\`text
${PRE_OUT}
\`\`\`

ランチャーは設計通り Fail-Closed（終了コード 77）で停止した。
名前空間ベースの実測値は、非特権 userns が許可された検証環境、または AppArmor プロファイル適用後の EVO-X3 で再実行して採取すること。
EOF
  echo "Benchmark blocked by ERR_USERNS_EPERM (exit 77). Report written to ${REPORT_FILE}"
  exit 77
elif [[ ${PRE_RC} -ne 0 ]]; then
  echo "ERROR: launcher preflight failed (rc=${PRE_RC}): ${PRE_OUT}" >&2
  exit 1
fi

python3 - "${LAUNCHER}" "${RUNNER}" "${REPORT_FILE}" <<'PYEOF'
import datetime
import os
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

launcher = sys.argv[1]
runner = sys.argv[2]
report_path = sys.argv[3]

def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)

def bench_startup(cmd, runs=30, env=None):
    latencies_ms = []
    # Warmup
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
    if r.returncode != 0:
        return None, r.returncode, r.stderr.strip()
    for _ in range(runs):
        t0 = time.perf_counter()
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        t1 = time.perf_counter()
        if r.returncode != 0:
            return None, r.returncode, f"failed on run with rc={r.returncode}"
        latencies_ms.append((t1 - t0) * 1000.0)
    latencies_ms.sort()
    return {
        "runs": runs,
        "min": latencies_ms[0],
        "p50": percentile(latencies_ms, 0.50),
        "p95": percentile(latencies_ms, 0.95),
        "max": latencies_ms[-1],
        "mean": statistics.mean(latencies_ms),
    }, 0, ""

def measure_rss_kb(cmd):
    if os.path.exists("/usr/bin/time"):
        r = subprocess.run(["/usr/bin/time", "-v"] + cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for line in r.stderr.splitlines():
            if "Maximum resident set size" in line:
                return int(line.split(":")[-1].strip()), r.returncode, "/usr/bin/time -v"
    # Fallback: wait4 via subprocess + ru_maxrss (note: ru_maxrss is max across all children so far)
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    return int(ru.ru_maxrss), r.returncode, "resource.getrusage(RUSAGE_CHILDREN)"

def bench_parallel(concurrency):
    def worker(idx):
        marker = f"sb_worker_{concurrency}_{idx}"
        script = (
            f"echo '{marker}' > /tmp/id && "
            f"sleep 0.1 && "
            f"val=$(cat /tmp/id) && "
            f"cnt=$(ls -1 /tmp | wc -l) && "
            f"echo \"$val:$cnt\""
        )
        t0 = time.perf_counter()
        r = subprocess.run([launcher, "--", "/bin/sh", "-c", script], capture_output=True, text=True)
        t1 = time.perf_counter()
        ok = (r.returncode == 0 and r.stdout.strip() == f"{marker}:1")
        return ok, (t1 - t0) * 1000.0, r.returncode, r.stdout.strip(), r.stderr.strip()

    t_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        results = list(ex.map(worker, range(concurrency)))
    t_wall_ms = (time.perf_counter() - t_start) * 1000.0
    ok_cnt = sum(1 for x in results if x[0])
    fail_cnt = concurrency - ok_cnt
    per_ms = sorted(x[1] for x in results)
    return {
        "concurrency": concurrency,
        "ok": ok_cnt,
        "fail": fail_cnt,
        "wall_ms": t_wall_ms,
        "p50_ms": percentile(per_ms, 0.50),
        "max_ms": per_ms[-1] if per_ms else 0.0,
    }

direct_stats, d_rc, d_err = bench_startup([launcher, "--", "/bin/true"], runs=30)
cg_env = os.environ.copy()
cg_env["NEON_SANDBOX_LAUNCHER"] = launcher
cg_check = subprocess.run(["bash", runner, "--require-cgroup", "--", "/bin/true"], env=cg_env, capture_output=True, text=True)
if cg_check.returncode == 0:
    cgroup_stats, c_rc, c_err = bench_startup(["bash", runner, "--require-cgroup", "--", "/bin/true"], runs=30, env=cg_env)
else:
    cgroup_stats, c_rc, c_err = None, cg_check.returncode, cg_check.stderr.strip()

rss_true_kb, rss_true_rc, rss_method = measure_rss_kb([launcher, "--", "/bin/true"])
rss_sh_kb, rss_sh_rc, _ = measure_rss_kb([launcher, "--", "/bin/sh", "-c", "sleep 0.2"])

par_results = [bench_parallel(n) for n in (4, 8, 16)]

lines = [
    "# neon_sandbox 実測ベンチマーク結果",
    "",
    f"- **計測日時**: {datetime.datetime.now().astimezone().isoformat()}",
    f"- **環境**: `{platform.platform()}` ({platform.machine()})",
    f"- **ランチャー**: `{launcher}`",
    "",
    "## 1. 起動時間（30 回実行、`/bin/true`）",
    "",
    "| 実行モード | 回数 | min (ms) | p50 (ms) | p95 (ms) | max (ms) | mean (ms) |",
    "|---|---:|---:|---:|---:|---:|---:|",
]

if direct_stats:
    lines.append(
        f"| 直接ランチャー | {direct_stats['runs']} | {direct_stats['min']:.2f} | "
        f"{direct_stats['p50']:.2f} | {direct_stats['p95']:.2f} | {direct_stats['max']:.2f} | {direct_stats['mean']:.2f} |"
    )
else:
    lines.append(f"| 直接ランチャー | - | FAILED (rc={d_rc}: {d_err}) | - | - | - | - |")

if cgroup_stats:
    lines.append(
        f"| `systemd-run --user --scope` (cgroup v2) | {cgroup_stats['runs']} | {cgroup_stats['min']:.2f} | "
        f"{cgroup_stats['p50']:.2f} | {cgroup_stats['p95']:.2f} | {cgroup_stats['max']:.2f} | {cgroup_stats['mean']:.2f} |"
    )
else:
    lines.append(f"| `systemd-run --user --scope` (cgroup v2) | - | SKIPPED (rc={c_rc}) | - | - | - | - |")

lines += [
    "",
    "## 2. メモリ消費（Max RSS）",
    "",
    f"- 計測手段: `{rss_method}`",
    "",
    "| ワークロード | Max RSS (KB) | Max RSS (MB) | 終了コード |",
    "|---|---:|---:|---:|",
    f"| 最小起動 (`/bin/true`) | {rss_true_kb} | {rss_true_kb / 1024.0:.2f} | {rss_true_rc} |",
    f"| シェル常駐 (`/bin/sh -c 'sleep 0.2'`) | {rss_sh_kb} | {rss_sh_kb / 1024.0:.2f} | {rss_sh_rc} |",
    "",
    "## 3. 並列実行時の挙動（同時起動 + `/tmp` 非干渉チェック）",
    "",
    "各サンドボックスは `/tmp/id` に固有 ID を書き込み、0.1 秒待機後に読み戻し、`/tmp` 内のファイル数が 1 であること（他インスタンスと漏洩しないこと）を検証。",
    "",
    "| 並列数 | 成功 | 失敗 | 全体経過時間 (ms) | 個別 p50 (ms) | 個別 max (ms) |",
    "|---:|---:|---:|---:|---:|---:|",
]

for pr in par_results:
    lines.append(
        f"| {pr['concurrency']} | {pr['ok']} | {pr['fail']} | {pr['wall_ms']:.2f} | {pr['p50_ms']:.2f} | {pr['max_ms']:.2f} |"
    )

with open(report_path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")

print(f"Benchmark complete. Report written to {report_path}")
PYEOF
