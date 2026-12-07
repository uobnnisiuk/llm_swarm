#!/usr/bin/env python3
"""H3: Measurement harness for resource release latency after guardian abort.

Measures elapsed time from trigger/kill timestamp (t0) to:
  (i)   procs_zero_ms            : all PIDs in swarm-test.slice disappear (cgroup.procs empty)
  (ii)  mem_current_zero_ms      : slice memory.current drops to near-zero (<= threshold)
  (iii) mem_available_recovered_ms: host MemAvailable recovers >= 90% of observed drop

Python 3.12+ standard library only. Runs strictly in isolated test slice on K8.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

import guardian
from guardian import GIB, MIB


@dataclass(frozen=True)
class ReleaseSample:
    wall_ts: float
    active_pids: int
    slice_mem_current_bytes: int
    host_mem_available_bytes: int


def compute_release_latencies(
    t0_wall: float,
    samples: list[ReleaseSample],
    mem_avail_baseline_bytes: int,
    mem_avail_min_bytes: int,
    mem_current_zero_threshold_bytes: int = 16 * MIB,
    recovery_fraction: float = 0.90,
) -> dict[str, float | None]:
    """Compute (i) procs_zero_ms, (ii) mem_current_zero_ms, (iii) mem_available_recovered_ms."""
    drop_bytes = max(0, mem_avail_baseline_bytes - mem_avail_min_bytes)
    recovery_target = mem_avail_min_bytes + int(drop_bytes * recovery_fraction)

    procs_zero_ms: float | None = None
    mem_current_zero_ms: float | None = None
    mem_avail_recovered_ms: float | None = None

    for s in samples:
        if s.wall_ts < t0_wall:
            continue
        dt_ms = max(0.0, (s.wall_ts - t0_wall) * 1000.0)
        if procs_zero_ms is None and s.active_pids == 0:
            procs_zero_ms = round(dt_ms, 2)
        if mem_current_zero_ms is None and s.slice_mem_current_bytes <= mem_current_zero_threshold_bytes:
            mem_current_zero_ms = round(dt_ms, 2)
        if mem_avail_recovered_ms is None and (
            drop_bytes == 0 or s.host_mem_available_bytes >= recovery_target
        ):
            mem_avail_recovered_ms = round(dt_ms, 2)

    return {
        "procs_zero_ms": procs_zero_ms,
        "mem_current_zero_ms": mem_current_zero_ms,
        "mem_available_recovered_ms": mem_avail_recovered_ms,
    }


def summarize_trials(trials: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute min / median / max across successful trials for each latency metric."""
    metrics = ("procs_zero_ms", "mem_current_zero_ms", "mem_available_recovered_ms")
    summary: dict[str, Any] = {"completed_trials": 0}
    completed = [t for t in trials if t.get("status") == "ok"]
    summary["completed_trials"] = len(completed)
    for key in metrics:
        vals = [float(t["latencies"][key]) for t in completed if t.get("latencies", {}).get(key) is not None]
        if vals:
            summary[key] = {
                "min": round(min(vals), 2),
                "median": round(statistics.median(vals), 2),
                "max": round(max(vals), 2),
                "n": len(vals),
            }
        else:
            summary[key] = None
    return summary


def _read_host_meminfo() -> tuple[int, int]:
    """Return (mem_total_bytes, mem_available_bytes) from /proc/meminfo."""
    text = Path("/proc/meminfo").read_text(encoding="utf-8")
    mem_avail, _ = guardian.parse_meminfo(text)
    mem_total = 0
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            mem_total = int(parts[1]) * 1024
            break
    return mem_total, mem_avail


def run_single_trial(
    target_mib: int,
    mode: str,
    rate_mib_per_sec: float,
    poll_interval_ms: int = 5,
    post_kill_window_sec: float = 5.0,
    memory_high_ratio: float | None = 0.75,
    trigger_mode: str = "trigger_e",
    min_host_headroom_mib: int = 1536,
) -> dict[str, Any]:
    """Execute one isolated K8 trial and measure release latencies."""
    mem_total, mem_avail_before = _read_host_meminfo()
    target_bytes = target_mib * MIB
    if mem_avail_before - target_bytes < min_host_headroom_mib * MIB:
        return {
            "target_mib": target_mib,
            "mode": mode,
            "trigger_mode": trigger_mode,
            "status": "skipped_insufficient_host_ram",
            "host_mem_total_mib": round(mem_total / MIB, 1),
            "host_mem_available_mib": round(mem_avail_before / MIB, 1),
            "reason": (
                f"Target {target_mib} MiB exceeds safe K8 headroom "
                f"(MemAvailable={mem_avail_before / MIB:.1f} MiB, "
                f"required headroom={min_host_headroom_mib} MiB)"
            ),
        }

    # Scope MemoryMax sized so Trigger (e) at 85% fires at ~target_mib
    scope_max_bytes = int((target_bytes / 0.85) + 16 * MIB)
    # Align up to 4 MiB
    scope_max_bytes = ((scope_max_bytes + 4 * MIB - 1) // (4 * MIB)) * (4 * MIB)
    cap_mib = int(scope_max_bytes / MIB)

    guardian_py = str(Path(__file__).resolve().parent / "guardian.py")
    dummy_py = str(Path(__file__).resolve().parent / "dummy_load.py")

    with tempfile.TemporaryDirectory(prefix="h3_latency_") as tmp:
        tmp_path = Path(tmp)
        state_dir = tmp_path / "state"
        cfg_path = tmp_path / "config.json"

        # Use K8-safe floors for (c)/(d) so 14 GiB host does not immediately fire (c)
        cfg_dict: dict[str, Any] = {
            "slice_name": guardian.DEFAULT_SLICE_NAME,
            "slice_memory_max_bytes": max(12 * GIB, scope_max_bytes + 512 * MIB),
            "default_scope_memory_max_bytes": scope_max_bytes,
            "sample_interval_ms": 50,
            "telemetry_interval_ms": 50,
            "mem_available_min_bytes": 1024 * MIB,
            "predict_floor_bytes": 512 * MIB,
            "cgroup_anon_ratio_limit": 0.85,
            "scope_memory_high_ratio": memory_high_ratio,
            "state_dir": str(state_dir),
        }
        cfg_path.write_text(json.dumps(cfg_dict, indent=2), encoding="utf-8")

        slice_rel = guardian.discover_slice_rel_path(guardian.DEFAULT_SLICE_NAME)
        slice_dir = guardian.resolve_verified_slice_dir(
            guardian.DEFAULT_CGROUP_ROOT, slice_rel, guardian.DEFAULT_SLICE_NAME
        )

        daemon_proc = subprocess.Popen(
            [sys.executable, guardian_py, "daemon", "--config", str(cfg_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        undertaker_proc: subprocess.Popen[str] | None = None
        workload_proc: subprocess.Popen[str] | None = None

        try:
            # Wait for fresh heartbeat
            hb_path = state_dir / "heartbeat.json"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if hb_path.is_file():
                    break
                time.sleep(0.02)
            if not hb_path.is_file():
                return {"target_mib": target_mib, "status": "error", "reason": "daemon heartbeat timeout"}

            if trigger_mode == "undertaker_sigkill":
                undertaker_proc = subprocess.Popen(
                    [
                        sys.executable,
                        guardian_py,
                        "undertaker",
                        "--config",
                        str(cfg_path),
                        "--heartbeat-timeout",
                        "1.5",
                        "--poll-interval-ms",
                        "50",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                time.sleep(0.15)

            _, mem_avail_baseline = _read_host_meminfo()

            run_cmd = [
                sys.executable,
                guardian_py,
                "run",
                "--config",
                str(cfg_path),
                "--memory-max",
                str(scope_max_bytes),
            ]
            if memory_high_ratio is None:
                run_cmd.append("--no-memory-high")
            else:
                run_cmd.extend(["--memory-high-ratio", str(memory_high_ratio)])

            # For undertaker_sigkill, allocate target_mib and hold, then SIGKILL daemon
            wl_cap = target_mib if trigger_mode == "undertaker_sigkill" else cap_mib
            wl_hold = 15.0 if trigger_mode == "undertaker_sigkill" else 5.0
            run_cmd.extend(
                [
                    "--",
                    sys.executable,
                    dummy_py,
                    "--mode",
                    mode,
                    "--rate-mib-per-sec",
                    str(rate_mib_per_sec),
                    "--cap-mib",
                    str(wl_cap),
                    "--chunk-mib",
                    "16",
                    "--hold-sec",
                    str(wl_hold),
                    "--quiet",
                ]
            )
            workload_proc = subprocess.Popen(
                run_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
            )

            abort_path = state_dir / "latest-abort.json"
            peak_slice_mem = 0
            min_mem_avail = mem_avail_baseline
            daemon_killed_for_test = False
            t_wait_deadline = time.monotonic() + max(30.0, (target_mib / max(10.0, rate_mib_per_sec)) * 4.0)

            while time.monotonic() < t_wait_deadline:
                mem_cur = guardian.read_slice_memory_current(slice_dir) or 0
                _, mem_av = _read_host_meminfo()
                if mem_cur > peak_slice_mem:
                    peak_slice_mem = mem_cur
                if mem_av < min_mem_avail:
                    min_mem_avail = mem_av

                if (
                    trigger_mode == "undertaker_sigkill"
                    and not daemon_killed_for_test
                    and mem_cur >= int(target_bytes * 0.90)
                ):
                    daemon_proc.kill()
                    daemon_proc.wait(timeout=2)
                    daemon_killed_for_test = True

                if abort_path.is_file():
                    break
                if workload_proc.poll() is not None and not abort_path.is_file():
                    break
                time.sleep(poll_interval_ms / 1000.0)

            if not abort_path.is_file():
                # Verifier fix (mochi, 2026-12-07): kill the workload before
                # reading stderr; reading a live process's PIPE blocks forever
                # (observed: harness hung >4 min in this path).
                if workload_proc.poll() is None:
                    workload_proc.kill()
                try:
                    wl_err = workload_proc.stderr.read() if workload_proc.stderr else ""
                except Exception:
                    wl_err = ""
                return {
                    "target_mib": target_mib,
                    "status": "error",
                    "reason": f"abort did not trigger (workload rc={workload_proc.poll()}, stderr={wl_err[:200]})",
                }

            abort_data = json.loads(abort_path.read_text(encoding="utf-8"))
            t0_wall = float(abort_data["ts_epoch"])

            # High-frequency post-kill sampling
            samples: list[ReleaseSample] = []
            post_deadline = time.monotonic() + post_kill_window_sec
            while time.monotonic() < post_deadline:
                now_w = time.time()
                pids = guardian.list_slice_active_pids(slice_dir)
                mem_cur = guardian.read_slice_memory_current(slice_dir) or 0
                _, mem_av = _read_host_meminfo()
                samples.append(
                    ReleaseSample(
                        wall_ts=now_w,
                        active_pids=len(pids),
                        slice_mem_current_bytes=mem_cur,
                        host_mem_available_bytes=mem_av,
                    )
                )
                # Stop early once all three milestones are met (after at least 200ms)
                lat = compute_release_latencies(
                    t0_wall=t0_wall,
                    samples=samples,
                    mem_avail_baseline_bytes=mem_avail_baseline,
                    mem_avail_min_bytes=min_mem_avail,
                )
                if (
                    all(v is not None for v in lat.values())
                    and (now_w - t0_wall) >= 0.2
                ):
                    break
                time.sleep(poll_interval_ms / 1000.0)

            latencies = compute_release_latencies(
                t0_wall=t0_wall,
                samples=samples,
                mem_avail_baseline_bytes=mem_avail_baseline,
                mem_avail_min_bytes=min_mem_avail,
            )
            return {
                "target_mib": target_mib,
                "mode": mode,
                "trigger_mode": trigger_mode,
                "status": "ok",
                "abort_source": abort_data.get("source"),
                "abort_reasons": abort_data.get("reasons"),
                "kill_method": abort_data.get("kill_report", {}).get("method"),
                "peak_slice_mem_mib": round(peak_slice_mem / MIB, 2),
                "mem_avail_baseline_mib": round(mem_avail_baseline / MIB, 2),
                "mem_avail_min_mib": round(min_mem_avail / MIB, 2),
                "latencies": latencies,
            }
        finally:
            for proc in (workload_proc, undertaker_proc, daemon_proc):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            # Safety cleanup of any leftover processes in test slice
            guardian.kill_test_slice(
                cgroup_root=guardian.DEFAULT_CGROUP_ROOT,
                slice_rel_path=slice_rel,
                slice_name=guardian.DEFAULT_SLICE_NAME,
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="measure_release_latency.py",
        description="H3 measurement harness for post-abort resource release latency.",
    )
    parser.add_argument(
        "--sizes-mib",
        type=int,
        nargs="+",
        default=[1024, 2048, 4096],
        help="Target allocation sizes in MiB (default: 1024 2048 4096)",
    )
    parser.add_argument("--trials", type=int, default=3, help="Trials per size (default: 3)")
    parser.add_argument("--mode", choices=("anon", "shmem"), default="anon")
    parser.add_argument("--rate-mib-per-sec", type=float, default=1024.0)
    parser.add_argument(
        "--trigger",
        choices=("trigger_e", "undertaker_sigkill"),
        default="trigger_e",
    )
    parser.add_argument("--memory-high-ratio", type=float, default=0.75)
    parser.add_argument("--no-memory-high", action="store_true")
    parser.add_argument("--output", help="Optional JSON output path")
    args = parser.parse_args(argv)

    high_ratio = None if args.no_memory_high else args.memory_high_ratio
    mem_total, mem_avail = _read_host_meminfo()
    report: dict[str, Any] = {
        "host_mem_total_mib": round(mem_total / MIB, 1),
        "host_mem_available_start_mib": round(mem_avail / MIB, 1),
        "mode": args.mode,
        "trigger": args.trigger,
        "memory_high_ratio": high_ratio,
        "results_by_size": {},
    }

    for size_mib in args.sizes_mib:
        trials: list[dict[str, Any]] = []
        for idx in range(args.trials):
            res = run_single_trial(
                target_mib=size_mib,
                mode=args.mode,
                rate_mib_per_sec=args.rate_mib_per_sec,
                memory_high_ratio=high_ratio,
                trigger_mode=args.trigger,
            )
            res["trial"] = idx + 1
            trials.append(res)
            if res.get("status") == "skipped_insufficient_host_ram":
                break
            time.sleep(0.3)
        report["results_by_size"][str(size_mib)] = {
            "summary": summarize_trials(trials),
            "trials": trials,
        }

    out_text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(out_text + "\n", encoding="utf-8")
    print(out_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
