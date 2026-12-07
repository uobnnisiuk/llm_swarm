#!/usr/bin/env python3
"""Testside Resource Guardian (testside guardian).

Protects production Qwen4 inference on EVO-X3 by isolating test workloads
inside a dedicated user systemd slice (swarm-test.slice) with MemorySwapMax=0
and running a high-frequency (<= 100 ms) memory/swap guardian daemon that
SIGKILLs only the test slice well before the production guard (+16 MiB / ~10s)
can trigger.

Invariants:
- Never sends signals to, stops, or modifies production processes or anything
  outside swarm-test.slice.
- Always verifies cgroup membership under swarm-test.slice before any kill.
- Fail-closed workload launch: requires fresh (< 1s) unlatched guardian
  heartbeat, existing test slice, and empirically verified memory.swap.max=0
  on the newly created scope before exec'ing the workload.
- Latches on abort (no automatic restart of workloads).
- Python 3.12+ standard library only, no root required.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import posixpath
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

KIB = 1024
MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

DEFAULT_SLICE_NAME = "swarm-test.slice"
DEFAULT_STATE_DIR = "~/.local/state/testside-guardian"
DEFAULT_SYSTEMD_USER_DIR = "~/.config/systemd/user"
DEFAULT_CGROUP_ROOT = "/sys/fs/cgroup"
DEFAULT_PROC_ROOT = "/proc"

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGTP]?i?B?)?\s*$", re.IGNORECASE)


def parse_size_bytes(value: str | int | float) -> int:
    """Parse byte size strings such as '8G', '512M', '2GiB', or integer bytes."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid size value: {value!r}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"Size must be non-negative: {value}")
        return value
    if isinstance(value, float):
        if value < 0:
            raise ValueError(f"Size must be non-negative: {value}")
        return int(value)
    match = _SIZE_RE.match(str(value))
    if not match:
        raise ValueError(f"Cannot parse byte size: {value!r}")
    num = float(match.group(1))
    unit = (match.group(2) or "").upper()
    multipliers = {
        "": 1,
        "B": 1,
        "K": KIB,
        "KB": KIB,
        "KIB": KIB,
        "M": MIB,
        "MB": MIB,
        "MIB": MIB,
        "G": GIB,
        "GB": GIB,
        "GIB": GIB,
        "T": GIB * 1024,
        "TB": GIB * 1024,
        "TIB": GIB * 1024,
    }
    if unit not in multipliers:
        raise ValueError(f"Unsupported size unit {unit!r} in {value!r}")
    return int(num * multipliers[unit])


def format_bytes(num_bytes: int | float | None) -> str:
    """Format bytes in human-readable binary units."""
    if num_bytes is None:
        return "n/a"
    val = float(num_bytes)
    sign = "-" if val < 0 else ""
    val = abs(val)
    for suffix, scale in (("GiB", GIB), ("MiB", MIB), ("KiB", KIB)):
        if val >= scale:
            return f"{sign}{val / scale:.2f} {suffix}"
    return f"{sign}{int(val)} B"


def utc_now_iso(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class GuardianConfig:
    """Configuration for testside guardian (all triggers overridable via JSON)."""

    slice_name: str = DEFAULT_SLICE_NAME
    slice_memory_max_bytes: int = 32 * GIB
    default_scope_memory_max_bytes: int = 8 * GIB
    sample_interval_ms: int = 50
    telemetry_interval_ms: int = 100

    # Trigger (a): single-sample swap delta >= +2 MiB (1/8 of prod +16 MiB)
    swap_delta_limit_bytes: int = 2 * MIB
    # Trigger (b): >= 512 pswpout pages in last 1 second
    pswpout_window_sec: float = 1.0
    pswpout_limit_pages: int = 512
    # Trigger (c): MemAvailable < 20 GiB
    mem_available_min_bytes: int = 20 * GIB
    # Trigger (d): drop rate over last 2s projects < 17 GiB within 2s
    predict_window_sec: float = 2.0
    predict_horizon_sec: float = 2.0
    predict_floor_bytes: int = 17 * GIB
    predict_min_span_sec: float = 0.2
    # Trigger (e): cgroup memory.stat (anon + shmem) >= 85% of finite memory.max
    cgroup_anon_ratio_limit: float = 0.85

    # H1/H4: Structural throttling via cgroup memory.high (ratio of MemoryMax, None disables)
    scope_memory_high_ratio: float | None = 0.75

    # H2: Daemon self-stall detection & independent undertaker watchdog
    daemon_max_loop_gap_sec: float = 1.0
    undertaker_heartbeat_timeout_sec: float = 1.5
    undertaker_poll_interval_ms: int = 100

    # Fail-closed launch heartbeat freshness (< 1.0s)
    heartbeat_max_age_sec: float = 1.0

    # Paths
    state_dir: str = DEFAULT_STATE_DIR
    cgroup_root: str = DEFAULT_CGROUP_ROOT
    proc_root: str = DEFAULT_PROC_ROOT
    systemd_user_dir: str = DEFAULT_SYSTEMD_USER_DIR
    residual_scan_dirs: list[str] = field(default_factory=lambda: ["/dev/shm", "/tmp"])

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if (
            not self.slice_name
            or "/" in self.slice_name
            or ".." in self.slice_name
            or not self.slice_name.endswith(".slice")
        ):
            raise ValueError(
                f"slice_name must be a valid systemd slice unit name without path separators: {self.slice_name!r}"
            )
        if not (1 <= self.sample_interval_ms <= 100):
            raise ValueError(
                f"sample_interval_ms must be between 1 and 100 ms (got {self.sample_interval_ms})"
            )
        if self.telemetry_interval_ms < 1:
            raise ValueError("telemetry_interval_ms must be >= 1")
        if self.swap_delta_limit_bytes <= 0:
            raise ValueError("swap_delta_limit_bytes must be > 0")
        if self.pswpout_window_sec <= 0:
            raise ValueError("pswpout_window_sec must be > 0")
        if self.pswpout_limit_pages <= 0:
            raise ValueError("pswpout_limit_pages must be > 0")
        if self.mem_available_min_bytes <= 0:
            raise ValueError("mem_available_min_bytes must be > 0")
        if self.predict_window_sec <= 0 or self.predict_horizon_sec <= 0:
            raise ValueError("predict_window_sec and predict_horizon_sec must be > 0")
        if self.predict_floor_bytes <= 0:
            raise ValueError("predict_floor_bytes must be > 0")
        if self.predict_min_span_sec < 0:
            raise ValueError("predict_min_span_sec must be >= 0")
        if (
            isinstance(self.cgroup_anon_ratio_limit, bool)
            or not (0.0 < float(self.cgroup_anon_ratio_limit) <= 1.0)
        ):
            raise ValueError(
                f"cgroup_anon_ratio_limit must be in (0.0, 1.0] (got {self.cgroup_anon_ratio_limit!r})"
            )
        if self.scope_memory_high_ratio is not None:
            if (
                isinstance(self.scope_memory_high_ratio, bool)
                or not (0.0 < float(self.scope_memory_high_ratio) < 1.0)
            ):
                raise ValueError(
                    f"scope_memory_high_ratio must be None or in (0.0, 1.0) "
                    f"(got {self.scope_memory_high_ratio!r})"
                )
        if (
            isinstance(self.daemon_max_loop_gap_sec, bool)
            or float(self.daemon_max_loop_gap_sec) <= 0
        ):
            raise ValueError("daemon_max_loop_gap_sec must be > 0")
        if (
            isinstance(self.undertaker_heartbeat_timeout_sec, bool)
            or float(self.undertaker_heartbeat_timeout_sec) <= 0
        ):
            raise ValueError("undertaker_heartbeat_timeout_sec must be > 0")
        if (
            isinstance(self.undertaker_poll_interval_ms, bool)
            or not (10 <= int(self.undertaker_poll_interval_ms) <= 1000)
        ):
            raise ValueError("undertaker_poll_interval_ms must be between 10 and 1000 ms")
        if self.heartbeat_max_age_sec <= 0:
            raise ValueError("heartbeat_max_age_sec must be > 0")
        if self.slice_memory_max_bytes <= 0 or self.default_scope_memory_max_bytes <= 0:
            raise ValueError("MemoryMax values must be > 0")

    @property
    def state_path(self) -> Path:
        return Path(os.path.expanduser(self.state_dir))

    @property
    def heartbeat_path(self) -> Path:
        return self.state_path / "heartbeat.json"

    @property
    def telemetry_path(self) -> Path:
        return self.state_path / "telemetry.jsonl"

    @property
    def latest_abort_path(self) -> Path:
        return self.state_path / "latest-abort.json"

    @property
    def undertaker_lock_path(self) -> Path:
        return self.state_path / "undertaker.lock"

    @property
    def undertaker_latch_path(self) -> Path:
        return self.state_path / "undertaker-latch.json"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GuardianConfig:
        kwargs: dict[str, Any] = {}
        size_fields = {
            "slice_memory_max_bytes",
            "default_scope_memory_max_bytes",
            "swap_delta_limit_bytes",
            "mem_available_min_bytes",
            "predict_floor_bytes",
        }
        valid_fields = set(cls.__dataclass_fields__.keys())
        unknown = set(data.keys()) - valid_fields
        if unknown:
            raise ValueError(f"Unknown config keys: {sorted(unknown)}")
        for key, value in data.items():
            if key in size_fields:
                kwargs[key] = parse_size_bytes(value)
            else:
                kwargs[key] = value
        return cls(**kwargs)

    @classmethod
    def from_file(cls, path: str | Path) -> GuardianConfig:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Config file must contain a JSON object")
        return cls.from_dict(data)


# ---------------------------------------------------------------------------
# /proc parsers
# ---------------------------------------------------------------------------


def parse_meminfo(text: str) -> tuple[int, int]:
    """Parse /proc/meminfo text and return (mem_available_bytes, swap_used_bytes)."""
    values_kb: dict[str, int] = {}
    needed = {"MemAvailable", "SwapTotal", "SwapFree"}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        key = key.strip()
        if key not in needed:
            continue
        parts = rest.strip().split()
        if not parts:
            raise ValueError(f"Malformed /proc/meminfo line for {key}: {line!r}")
        try:
            val = int(parts[0])
        except ValueError as exc:
            raise ValueError(f"Non-integer value in /proc/meminfo for {key}: {line!r}") from exc
        if val < 0:
            raise ValueError(f"Negative value in /proc/meminfo for {key}: {val}")
        unit = parts[1].lower() if len(parts) >= 2 else "kb"
        if unit == "kb":
            values_kb[key] = val * KIB
        elif unit == "b":
            values_kb[key] = val
        elif unit == "mb":
            values_kb[key] = val * MIB
        else:
            raise ValueError(f"Unexpected unit {unit!r} in /proc/meminfo line: {line!r}")

    missing = needed - set(values_kb.keys())
    if missing:
        raise ValueError(f"Missing required /proc/meminfo fields: {sorted(missing)}")

    mem_available = values_kb["MemAvailable"]
    swap_used = max(0, values_kb["SwapTotal"] - values_kb["SwapFree"])
    return mem_available, swap_used


def parse_vmstat(text: str) -> int:
    """Parse /proc/vmstat text and return cumulative pswpout page count."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "pswpout":
            try:
                val = int(parts[1])
            except ValueError as exc:
                raise ValueError(f"Non-integer pswpout in /proc/vmstat: {line!r}") from exc
            if val < 0:
                raise ValueError(f"Negative pswpout in /proc/vmstat: {val}")
            return val
    raise ValueError("Missing 'pswpout' entry in /proc/vmstat")


def parse_proc_cgroup_v2(text: str) -> str:
    """Parse /proc/<pid>/cgroup text and return the unified cgroup v2 path."""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("0::"):
            cg_path = line[3:]
            if not cg_path.startswith("/"):
                raise ValueError(f"Invalid cgroup v2 path in /proc/pid/cgroup: {line!r}")
            return posixpath.normpath(cg_path)
    raise ValueError("No cgroup v2 (0::) entry found in cgroup file")


def compute_memory_high_bytes(memory_max_bytes: int, ratio: float | None) -> int | None:
    """Compute page-aligned MemoryHigh bytes from MemoryMax and ratio in (0, 1)."""
    if ratio is None:
        return None
    if isinstance(ratio, bool) or not (0.0 < float(ratio) < 1.0):
        raise ValueError(f"memory_high_ratio must be in (0.0, 1.0) (got {ratio!r})")
    if memory_max_bytes <= 0:
        raise ValueError(f"memory_max_bytes must be > 0 (got {memory_max_bytes})")
    page_size = 4096
    raw = int(memory_max_bytes * float(ratio))
    aligned = (raw // page_size) * page_size
    if aligned <= 0:
        aligned = min(page_size, memory_max_bytes)
    if memory_max_bytes > page_size and aligned >= memory_max_bytes:
        aligned = ((memory_max_bytes - 1) // page_size) * page_size
    return aligned


def parse_memory_events(text: str) -> dict[str, int]:
    """Parse cgroup v2 memory.events text into a key -> count dict."""
    events: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        key = parts[0]
        try:
            val = int(parts[1])
        except ValueError:
            continue
        if val >= 0:
            events[key] = val
    return events


def parse_memory_stat(text: str) -> dict[str, int]:
    """Parse cgroup v2 memory.stat text into a key -> bytes dict."""
    stats: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        key = parts[0]
        try:
            val = int(parts[1])
        except ValueError:
            continue
        if val >= 0:
            stats[key] = val
    return stats


@dataclass(frozen=True)
class CgroupAnonStat:
    """Point-in-time non-reclaimable (anon + shmem) usage vs finite memory.max for a cgroup."""

    cgroup: str
    anon_bytes: int
    memory_max_bytes: int
    shmem_bytes: int = 0
    file_bytes: int | None = None
    high_events: int = 0
    oom_kill_events: int = 0

    @property
    def total_bytes(self) -> int:
        return self.anon_bytes + self.shmem_bytes

    @property
    def nonreclaim_ratio(self) -> float:
        if self.memory_max_bytes <= 0:
            return 0.0
        return self.total_bytes / self.memory_max_bytes

    @property
    def anon_ratio(self) -> float:
        """Backward-compatible alias for (anon + shmem) / memory.max ratio."""
        return self.nonreclaim_ratio


@dataclass(frozen=True)
class Sample:
    """A single point-in-time memory/swap telemetry sample."""

    mono_ts: float
    wall_ts: float
    mem_available_bytes: int
    swap_used_bytes: int
    pswpout_pages: int


def read_sample(
    proc_root: str = DEFAULT_PROC_ROOT,
    now_mono: float | None = None,
    now_wall: float | None = None,
) -> Sample:
    """Read /proc/meminfo and /proc/vmstat into a Sample."""
    proc = Path(proc_root)
    meminfo_text = (proc / "meminfo").read_text(encoding="utf-8")
    vmstat_text = (proc / "vmstat").read_text(encoding="utf-8")
    mono_ts = time.monotonic() if now_mono is None else now_mono
    wall_ts = time.time() if now_wall is None else now_wall
    mem_available, swap_used = parse_meminfo(meminfo_text)
    pswpout = parse_vmstat(vmstat_text)
    return Sample(
        mono_ts=mono_ts,
        wall_ts=wall_ts,
        mem_available_bytes=mem_available,
        swap_used_bytes=swap_used,
        pswpout_pages=pswpout,
    )


# ---------------------------------------------------------------------------
# Trigger evaluation engine
# ---------------------------------------------------------------------------


@dataclass
class TriggerDecision:
    """Result of evaluating a Sample against the guardian triggers."""

    triggered: bool
    newly_triggered: bool
    latched: bool
    reasons: list[str]
    metrics: dict[str, Any]


class TriggerEvaluator:
    """Evaluates triggers (a)-(e) with baseline tracking and latching."""

    def __init__(self, config: GuardianConfig) -> None:
        self.config = config
        self.baseline: Sample | None = None
        self.pswpout_window: deque[tuple[float, int]] = deque()
        self.mem_window: deque[tuple[float, int]] = deque()
        self.latched: bool = False
        self.latch_reasons: list[str] = []
        self.latch_sample: Sample | None = None

    def evaluate(
        self,
        sample: Sample,
        cgroup_stats: list[CgroupAnonStat] | None = None,
        loop_gap_sec: float | None = None,
    ) -> TriggerDecision:
        if self.baseline is None:
            self.baseline = sample

        # Maintain rolling 1s window for pswpout
        self.pswpout_window.append((sample.mono_ts, sample.pswpout_pages))
        pswp_cutoff = sample.mono_ts - self.config.pswpout_window_sec
        while len(self.pswpout_window) > 1 and self.pswpout_window[0][0] < pswp_cutoff:
            self.pswpout_window.popleft()

        oldest_pswp_ts, oldest_pswp_pages = self.pswpout_window[0]
        pswpout_1s_pages = max(0, sample.pswpout_pages - oldest_pswp_pages)
        pswp_dt = sample.mono_ts - oldest_pswp_ts
        pswpout_rate_per_sec = (pswpout_1s_pages / pswp_dt) if pswp_dt > 0 else 0.0

        # Maintain rolling 2s window for MemAvailable OLS slope
        self.mem_window.append((sample.mono_ts, sample.mem_available_bytes))
        mem_cutoff = sample.mono_ts - self.config.predict_window_sec
        while len(self.mem_window) > 1 and self.mem_window[0][0] < mem_cutoff:
            self.mem_window.popleft()

        drop_rate_bps: float | None = None
        predicted_mem_available_bytes: float | None = None
        mem_span = self.mem_window[-1][0] - self.mem_window[0][0]
        if len(self.mem_window) >= 2 and mem_span >= self.config.predict_min_span_sec:
            t0 = self.mem_window[0][0]
            n = len(self.mem_window)
            xs = [t - t0 for t, _ in self.mem_window]
            ys = [float(m) for _, m in self.mem_window]
            mean_x = sum(xs) / n
            mean_y = sum(ys) / n
            denom = sum((x - mean_x) ** 2 for x in xs)
            if denom > 0.0:
                slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
                drop_rate_bps = max(0.0, -slope)
                predicted_mem_available_bytes = (
                    sample.mem_available_bytes
                    - drop_rate_bps * self.config.predict_horizon_sec
                )

        swap_delta_bytes = sample.swap_used_bytes - self.baseline.swap_used_bytes

        reasons: list[str] = []
        # (a) Single-sample swap delta >= +2 MiB
        if swap_delta_bytes >= self.config.swap_delta_limit_bytes:
            reasons.append(
                f"swap_delta_exceeded: delta={format_bytes(swap_delta_bytes)} "
                f">= limit={format_bytes(self.config.swap_delta_limit_bytes)}"
            )
        # (b) Last 1s pswpout >= 512 pages
        if pswpout_1s_pages >= self.config.pswpout_limit_pages:
            reasons.append(
                f"pswpout_rate_exceeded: pswpout_1s={pswpout_1s_pages} pages "
                f">= limit={self.config.pswpout_limit_pages} pages"
            )
        # (c) MemAvailable < 20 GiB
        if sample.mem_available_bytes < self.config.mem_available_min_bytes:
            reasons.append(
                f"mem_available_below_floor: mem_available={format_bytes(sample.mem_available_bytes)} "
                f"< floor={format_bytes(self.config.mem_available_min_bytes)}"
            )
        # (d) Drop rate over last 2s projects < 17 GiB within 2s
        if (
            predicted_mem_available_bytes is not None
            and drop_rate_bps is not None
            and drop_rate_bps > 0.0
            and predicted_mem_available_bytes < self.config.predict_floor_bytes
        ):
            reasons.append(
                f"mem_available_predicted_breach: predicted={format_bytes(predicted_mem_available_bytes)} "
                f"in {self.config.predict_horizon_sec:.1f}s (drop_rate={format_bytes(drop_rate_bps)}/s) "
                f"< floor={format_bytes(self.config.predict_floor_bytes)}"
            )
        # (e) cgroup memory.stat (anon + shmem) >= cgroup_anon_ratio_limit * finite memory.max
        # Note: in cgroup v2, tmpfs/shmem is counted in 'shmem' (and as a subset of 'file'),
        # so we sum 'anon' + 'shmem' and intentionally do NOT add 'file' (no double-counting).
        max_anon_stat: CgroupAnonStat | None = None
        max_high_events = 0
        max_oom_kill_events = 0
        for st in cgroup_stats or ():
            if st.high_events > max_high_events:
                max_high_events = st.high_events
            if st.oom_kill_events > max_oom_kill_events:
                max_oom_kill_events = st.oom_kill_events
            if st.memory_max_bytes <= 0:
                continue
            if max_anon_stat is None or st.nonreclaim_ratio > max_anon_stat.nonreclaim_ratio:
                max_anon_stat = st
            if st.nonreclaim_ratio >= self.config.cgroup_anon_ratio_limit:
                reasons.append(
                    f"cgroup_anon_near_limit: cgroup={st.cgroup} "
                    f"anon={format_bytes(st.anon_bytes)} ({st.anon_bytes} B) + "
                    f"shmem={format_bytes(st.shmem_bytes)} ({st.shmem_bytes} B) = "
                    f"total={format_bytes(st.total_bytes)} ({st.total_bytes} B) / "
                    f"max={format_bytes(st.memory_max_bytes)} ({st.memory_max_bytes} B) "
                    f"({st.nonreclaim_ratio * 100:.1f}% >= {self.config.cgroup_anon_ratio_limit * 100:.1f}%)"
                )

        # H2: Daemon self-stall detection (loop gap >= daemon_max_loop_gap_sec)
        if loop_gap_sec is not None and loop_gap_sec >= self.config.daemon_max_loop_gap_sec:
            reasons.append(
                f"daemon_loop_stall_detected: gap={loop_gap_sec:.3f}s "
                f">= limit={self.config.daemon_max_loop_gap_sec:.3f}s"
            )

        triggered = bool(reasons)
        newly_triggered = triggered and not self.latched
        if newly_triggered:
            self.latched = True
            self.latch_reasons = list(reasons)
            self.latch_sample = sample

        metrics = {
            "mem_available_bytes": sample.mem_available_bytes,
            "swap_used_bytes": sample.swap_used_bytes,
            "swap_delta_bytes": swap_delta_bytes,
            "pswpout_pages": sample.pswpout_pages,
            "pswpout_1s_pages": pswpout_1s_pages,
            "pswpout_rate_per_sec": round(pswpout_rate_per_sec, 2),
            "drop_rate_bps": round(drop_rate_bps, 2) if drop_rate_bps is not None else None,
            "predicted_mem_available_bytes": (
                round(predicted_mem_available_bytes, 2)
                if predicted_mem_available_bytes is not None
                else None
            ),
            "max_cgroup_anon_ratio": (
                round(max_anon_stat.nonreclaim_ratio, 4) if max_anon_stat is not None else None
            ),
            "max_cgroup_high_events": max_high_events,
            "max_cgroup_oom_kill_events": max_oom_kill_events,
            "loop_gap_sec": round(loop_gap_sec, 4) if loop_gap_sec is not None else None,
            "max_cgroup_anon_target": (
                {
                    "cgroup": max_anon_stat.cgroup,
                    "anon_bytes": max_anon_stat.anon_bytes,
                    "shmem_bytes": max_anon_stat.shmem_bytes,
                    "total_bytes": max_anon_stat.total_bytes,
                    "memory_max_bytes": max_anon_stat.memory_max_bytes,
                    "file_bytes": max_anon_stat.file_bytes,
                    "high_events": max_anon_stat.high_events,
                    "oom_kill_events": max_anon_stat.oom_kill_events,
                    "ratio": round(max_anon_stat.nonreclaim_ratio, 4),
                    "anon_ratio": round(max_anon_stat.nonreclaim_ratio, 4),
                }
                if max_anon_stat is not None
                else None
            ),
        }
        return TriggerDecision(
            triggered=triggered,
            newly_triggered=newly_triggered,
            latched=self.latched,
            reasons=reasons,
            metrics=metrics,
        )


# ---------------------------------------------------------------------------
# Cgroup verification & safe slice killer
# ---------------------------------------------------------------------------


def validate_slice_rel_path(slice_rel_path: str, slice_name: str) -> str:
    """Validate that slice_rel_path is a safe, non-root path ending with /<slice_name>."""
    if not slice_rel_path or not slice_rel_path.startswith("/"):
        raise ValueError(f"slice_rel_path must start with '/': {slice_rel_path!r}")
    if ".." in slice_rel_path.split("/"):
        raise ValueError(f"slice_rel_path must not contain '..': {slice_rel_path!r}")
    norm = posixpath.normpath(slice_rel_path)
    if norm == "/" or posixpath.basename(norm) != slice_name:
        raise ValueError(
            f"slice_rel_path {norm!r} does not end with expected slice name {slice_name!r}"
        )
    return norm


def is_cgroup_within_slice(cgroup_rel_path: str, slice_rel_path: str, slice_name: str) -> bool:
    """Return True iff cgroup_rel_path is equal to or a strict descendant of slice_rel_path."""
    try:
        norm_slice = validate_slice_rel_path(slice_rel_path, slice_name)
    except ValueError:
        return False
    if not cgroup_rel_path or not cgroup_rel_path.startswith("/"):
        return False
    if ".." in cgroup_rel_path.split("/"):
        return False
    norm_cg = posixpath.normpath(cgroup_rel_path)
    return norm_cg == norm_slice or norm_cg.startswith(norm_slice + "/")


def resolve_verified_slice_dir(
    cgroup_root: str | Path,
    slice_rel_path: str,
    slice_name: str,
) -> Path:
    """Resolve and verify the filesystem directory for the test slice under cgroup_root."""
    norm_slice = validate_slice_rel_path(slice_rel_path, slice_name)
    root_real = Path(cgroup_root).resolve()
    candidate = root_real / norm_slice.lstrip("/")
    if candidate.is_symlink():
        raise ValueError(f"Refusing symlinked slice cgroup path: {candidate}")
    target_real = candidate.resolve()
    if target_real == root_real or not target_real.is_relative_to(root_real):
        raise ValueError(f"Slice path escapes cgroup root: {target_real}")
    if target_real.name != slice_name:
        raise ValueError(
            f"Resolved slice directory {target_real} does not end with {slice_name!r}"
        )
    if not target_real.is_dir():
        raise FileNotFoundError(f"Slice cgroup directory does not exist: {target_real}")
    return target_real


def pid_in_test_slice(
    pid: int,
    slice_rel_path: str,
    slice_name: str,
    proc_root: str | Path = DEFAULT_PROC_ROOT,
) -> bool:
    """Verify via /proc/<pid>/cgroup that pid belongs to swarm-test.slice (fail-closed)."""
    if pid <= 1:
        return False
    cg_file = Path(proc_root) / str(pid) / "cgroup"
    try:
        text = cg_file.read_text(encoding="utf-8")
        proc_cg = parse_proc_cgroup_v2(text)
    except (OSError, ValueError):
        return False
    return is_cgroup_within_slice(proc_cg, slice_rel_path, slice_name)


@dataclass
class KillReport:
    """Audit record of a slice kill operation."""

    method: str
    slice_dir: str
    killed_pids: list[int] = field(default_factory=list)
    skipped_pids: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    success: bool = False


def kill_test_slice(
    cgroup_root: str | Path,
    slice_rel_path: str,
    slice_name: str = DEFAULT_SLICE_NAME,
    proc_root: str | Path = DEFAULT_PROC_ROOT,
    kill_fn: Callable[[int, int], None] | None = None,
    self_pid: int | None = None,
    max_passes: int = 5,
) -> KillReport:
    """SIGKILL all processes strictly inside swarm-test.slice.

    Uses cgroup.kill if available on the verified slice directory; otherwise
    walks cgroup.procs under the verified slice directory and sends SIGKILL
    only to PIDs whose /proc/<pid>/cgroup confirms membership in swarm-test.slice.
    """
    actual_kill = os.kill if kill_fn is None else kill_fn
    my_pid = os.getpid() if self_pid is None else self_pid

    try:
        slice_dir = resolve_verified_slice_dir(cgroup_root, slice_rel_path, slice_name)
    except (OSError, ValueError) as exc:
        return KillReport(
            method="refused",
            slice_dir="",
            errors=[f"Slice verification failed: {exc}"],
            success=False,
        )

    # Method 1: cgroup.kill on verified slice directory
    kill_file = slice_dir / "cgroup.kill"
    if kill_file.exists() and not kill_file.is_symlink():
        try:
            resolved_kill = kill_file.resolve()
            if resolved_kill.is_relative_to(slice_dir) and resolved_kill.parent == slice_dir:
                resolved_kill.write_text("1\n", encoding="utf-8")
                return KillReport(
                    method="cgroup.kill",
                    slice_dir=str(slice_dir),
                    success=True,
                )
        except OSError as exc:
            # Fall through to cgroup.procs fallback if cgroup.kill cannot be written
            fallback_note = f"cgroup.kill write failed ({exc}); falling back to cgroup.procs"
        else:
            fallback_note = "cgroup.kill path check failed; falling back to cgroup.procs"
    else:
        fallback_note = ""

    # Method 2: cgroup.procs fallback with per-PID /proc/<pid>/cgroup verification
    killed: list[int] = []
    skipped: list[dict[str, Any]] = []
    errors: list[str] = [fallback_note] if fallback_note else []
    seen_skipped: set[int] = set()

    for _pass in range(max(1, max_passes)):
        pass_pids: list[int] = []
        for dirpath, _dirnames, filenames in os.walk(slice_dir, followlinks=False):
            current_dir = Path(dirpath)
            if current_dir.is_symlink():
                continue
            try:
                resolved_dir = current_dir.resolve()
            except OSError:
                continue
            if not resolved_dir.is_relative_to(slice_dir):
                continue
            if "cgroup.procs" not in filenames:
                continue
            procs_file = resolved_dir / "cgroup.procs"
            if procs_file.is_symlink():
                continue
            try:
                content = procs_file.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"Failed reading {procs_file}: {exc}")
                continue
            for line in content.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    pid = int(line)
                except ValueError:
                    continue
                pass_pids.append(pid)

        killed_this_pass = 0
        for pid in pass_pids:
            if pid <= 1 or pid == my_pid:
                if pid not in seen_skipped:
                    seen_skipped.add(pid)
                    skipped.append({"pid": pid, "reason": "protected_pid"})
                continue
            if not pid_in_test_slice(pid, slice_rel_path, slice_name, proc_root=proc_root):
                if pid not in seen_skipped:
                    seen_skipped.add(pid)
                    skipped.append({"pid": pid, "reason": "outside_test_slice"})
                continue
            try:
                actual_kill(pid, signal.SIGKILL)
                killed.append(pid)
                killed_this_pass += 1
            except ProcessLookupError:
                pass
            except OSError as exc:
                errors.append(f"Failed SIGKILL pid={pid}: {exc}")

        if killed_this_pass == 0:
            break

    return KillReport(
        method="cgroup.procs",
        slice_dir=str(slice_dir),
        killed_pids=killed,
        skipped_pids=skipped,
        errors=errors,
        success=True,
    )


def read_cgroup_value(cgroup_dir: Path, filename: str) -> str | None:
    path = cgroup_dir / filename
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def read_slice_memory_current(cgroup_dir: Path | None) -> int | None:
    if cgroup_dir is None:
        return None
    val = read_cgroup_value(cgroup_dir, "memory.current")
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def scan_slice_cgroup_anon(
    slice_dir: Path | None,
    slice_name: str = DEFAULT_SLICE_NAME,
) -> list[CgroupAnonStat]:
    """Scan the test slice itself and all child cgroups (scopes) for (anon + shmem) vs finite memory.max.

    Cgroups whose memory.max is 'max' (unbounded), missing, or non-positive are skipped.
    Non-reclaimable 'anon' + 'shmem' from memory.stat is evaluated against memory.max
    (under MemorySwapMax=0, tmpfs/shmem cannot be swapped out and is non-reclaimable).
    Regular file page cache ('file' minus 'shmem') is reclaimable and intentionally excluded;
    'file' itself is never added so 'shmem' is not double-counted.
    """
    if slice_dir is None:
        return []
    try:
        slice_real = slice_dir.resolve()
    except OSError:
        return []
    if not slice_real.is_dir():
        return []

    results: list[CgroupAnonStat] = []
    for dirpath, dirnames, _filenames in os.walk(slice_real, followlinks=False):
        dirnames.sort()
        current_dir = Path(dirpath)
        if current_dir.is_symlink():
            continue
        try:
            resolved_dir = current_dir.resolve()
        except OSError:
            continue
        if not resolved_dir.is_relative_to(slice_real):
            continue

        mem_max_str = read_cgroup_value(resolved_dir, "memory.max")
        if mem_max_str is None or mem_max_str == "max":
            continue
        try:
            mem_max_bytes = int(mem_max_str)
        except ValueError:
            continue
        if mem_max_bytes <= 0:
            continue

        stat_text = read_cgroup_value(resolved_dir, "memory.stat")
        if stat_text is None:
            continue
        stats = parse_memory_stat(stat_text)
        if "anon" not in stats and "shmem" not in stats:
            continue

        events_text = read_cgroup_value(resolved_dir, "memory.events")
        events = parse_memory_events(events_text) if events_text is not None else {}

        rel = resolved_dir.relative_to(slice_real)
        cg_label = slice_name if rel == Path(".") else f"{slice_name}/{rel.as_posix()}"
        results.append(
            CgroupAnonStat(
                cgroup=cg_label,
                anon_bytes=stats.get("anon", 0),
                shmem_bytes=stats.get("shmem", 0),
                memory_max_bytes=mem_max_bytes,
                file_bytes=stats.get("file"),
                high_events=events.get("high", 0),
                oom_kill_events=events.get("oom_kill", 0),
            )
        )
    return results


# ---------------------------------------------------------------------------
# Systemd user slice discovery & setup
# ---------------------------------------------------------------------------


def discover_slice_rel_path(
    slice_name: str,
    cgroup_root: str = DEFAULT_CGROUP_ROOT,
    proc_root: str = DEFAULT_PROC_ROOT,
) -> str:
    """Discover the cgroup v2 relative path of the user systemd slice."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", "-p", "ControlGroup", "--value", slice_name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        cg = proc.stdout.strip()
        if proc.returncode == 0 and cg and cg.startswith("/"):
            return validate_slice_rel_path(cg, slice_name)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    # Fallback: infer from uid standard user systemd hierarchy
    uid = os.getuid()
    inferred = f"/user.slice/user-{uid}.slice/user@{uid}.service/{slice_name}"
    if (Path(cgroup_root) / inferred.lstrip("/")).is_dir():
        return validate_slice_rel_path(inferred, slice_name)

    # Fallback: infer from /proc/self/cgroup if running under user@<uid>.service
    try:
        self_cg = parse_proc_cgroup_v2(
            (Path(proc_root) / "self" / "cgroup").read_text(encoding="utf-8")
        )
        marker = f"user@{uid}.service"
        if marker in self_cg:
            prefix = self_cg[: self_cg.index(marker) + len(marker)]
            return validate_slice_rel_path(f"{prefix}/{slice_name}", slice_name)
    except (OSError, ValueError):
        pass

    return validate_slice_rel_path(inferred, slice_name)


def setup_user_slice(config: GuardianConfig) -> dict[str, Any]:
    """Create and start user systemd slice with MemoryMax and MemorySwapMax=0."""
    unit_dir = Path(os.path.expanduser(config.systemd_user_dir))
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / config.slice_name
    unit_content = (
        "[Unit]\n"
        "Description=Testside Guardian isolated slice for test workloads\n\n"
        "[Slice]\n"
        "MemoryAccounting=yes\n"
        f"MemoryMax={config.slice_memory_max_bytes}\n"
        "MemorySwapMax=0\n"
    )
    unit_path.write_text(unit_content, encoding="utf-8")

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=10)
    subprocess.run(["systemctl", "--user", "start", config.slice_name], check=True, timeout=10)

    slice_rel = discover_slice_rel_path(
        config.slice_name, cgroup_root=config.cgroup_root, proc_root=config.proc_root
    )
    slice_dir = resolve_verified_slice_dir(config.cgroup_root, slice_rel, config.slice_name)
    swap_max = read_cgroup_value(slice_dir, "memory.swap.max")
    mem_max = read_cgroup_value(slice_dir, "memory.max")
    if swap_max != "0":
        raise RuntimeError(
            f"Slice {config.slice_name} memory.swap.max is {swap_max!r}, expected '0'. "
            "Check systemd user cgroup v2 delegation (Delegate=memory)."
        )
    return {
        "unit_path": str(unit_path),
        "slice_rel_path": slice_rel,
        "slice_dir": str(slice_dir),
        "memory_max": mem_max,
        "memory_swap_max": swap_max,
    }


# ---------------------------------------------------------------------------
# Atomic state / heartbeat / telemetry / abort writers
# ---------------------------------------------------------------------------


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def check_heartbeat(
    config: GuardianConfig,
    now_wall: float | None = None,
    pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify guardian heartbeat is fresh (< heartbeat_max_age_sec), alive, and not latched."""
    hb_path = config.heartbeat_path
    if not hb_path.is_file():
        return False, f"Guardian heartbeat not found: {hb_path}", None
    try:
        data = json.loads(hb_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"Failed to read guardian heartbeat: {exc}", None

    if not isinstance(data, dict):
        return False, "Malformed guardian heartbeat JSON", None

    ts_wall = data.get("timestamp_wall")
    pid = data.get("pid")
    latched = bool(data.get("latched", False))

    if not isinstance(ts_wall, (int, float)) or not isinstance(pid, int):
        return False, "Heartbeat missing timestamp_wall or pid", data

    now = time.time() if now_wall is None else now_wall
    age = now - float(ts_wall)
    if age < -5.0:
        return False, f"Heartbeat timestamp is in the future (age={age:.3f}s)", data
    if age >= config.heartbeat_max_age_sec:
        return (
            False,
            f"Guardian heartbeat is stale (age={age:.3f}s >= {config.heartbeat_max_age_sec:.3f}s)",
            data,
        )
    if not pid_alive_fn(pid):
        return False, f"Guardian daemon pid={pid} is not running", data
    if latched:
        return (
            False,
            "Guardian is LATCHED after an abort; refusing to launch new workloads until reset/restart",
            data,
        )
    return True, f"ok (age={age:.3f}s, pid={pid})", data


def list_slice_active_pids(slice_dir: Path | None) -> list[int]:
    """Return sorted unique PIDs currently listed in cgroup.procs under slice_dir."""
    if slice_dir is None:
        return []
    try:
        slice_real = slice_dir.resolve()
    except OSError:
        return []
    if not slice_real.is_dir():
        return []
    pids: set[int] = set()
    for dirpath, _dirnames, filenames in os.walk(slice_real, followlinks=False):
        current_dir = Path(dirpath)
        if current_dir.is_symlink():
            continue
        try:
            resolved_dir = current_dir.resolve()
        except OSError:
            continue
        if not resolved_dir.is_relative_to(slice_real):
            continue
        if "cgroup.procs" not in filenames:
            continue
        procs_file = resolved_dir / "cgroup.procs"
        if procs_file.is_symlink():
            continue
        try:
            content = procs_file.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                pid = int(line)
            except ValueError:
                continue
            if pid > 0:
                pids.add(pid)
    return sorted(pids)


_DUMMY_BACKING_RE = re.compile(r"^dummy_load_(shmem|file)_(\d+)\.bin$")


def detect_residual_backing_files(
    scan_dirs: list[str] | tuple[str, ...] = ("/dev/shm", "/tmp"),
    uid: int | None = None,
    pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> list[dict[str, Any]]:
    """Read-only audit for residual dummy_load backing files after an abort.

    Intentionally does NOT delete files automatically to avoid accidental
    deletion of unrelated or concurrently used files.
    """
    owner_uid = os.getuid() if uid is None else uid
    found: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for raw_dir in scan_dirs:
        base = Path(os.path.expanduser(raw_dir))
        if not base.is_dir() or base.is_symlink():
            continue
        try:
            entries = sorted(os.scandir(base), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            match = _DUMMY_BACKING_RE.match(entry.name)
            if not match:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_uid != owner_uid:
                continue
            full_path = str(Path(entry.path))
            if full_path in seen_paths:
                continue
            seen_paths.add(full_path)
            pid = int(match.group(2))
            found.append(
                {
                    "path": full_path,
                    "mode": match.group(1),
                    "pid": pid,
                    "pid_alive": bool(pid_alive_fn(pid)),
                    "size_bytes": int(st.st_size),
                    "allocated_bytes": int(st.st_blocks * 512),
                }
            )
    return found


def verify_scope_cgroup(
    cgroup_root: str | Path,
    proc_root: str | Path,
    slice_name: str,
    slice_rel_path: str | None = None,
    expected_memory_max: int | None = None,
    expected_memory_high: int | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Empirically verify the current process is inside a scope under swarm-test.slice
    with memory.swap.max == '0', memory.max bounded, and optional memory.high configured."""
    info: dict[str, Any] = {}
    try:
        self_cg = parse_proc_cgroup_v2(
            (Path(proc_root) / "self" / "cgroup").read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        return False, f"Failed to read /proc/self/cgroup: {exc}", info

    info["self_cgroup"] = self_cg

    # Verify membership under slice_name
    if slice_rel_path is not None:
        if not is_cgroup_within_slice(self_cg, slice_rel_path, slice_name):
            return (
                False,
                f"Scope cgroup {self_cg!r} is not inside test slice {slice_rel_path!r}",
                info,
            )
        if posixpath.normpath(self_cg) == posixpath.normpath(slice_rel_path):
            return (
                False,
                f"Process is directly in slice {slice_rel_path!r}, not a child scope",
                info,
            )
    else:
        parts = [p for p in self_cg.split("/") if p]
        if slice_name not in parts or parts[-1] == slice_name:
            return (
                False,
                f"Scope cgroup {self_cg!r} is not a child scope under {slice_name!r}",
                info,
            )

    root_real = Path(cgroup_root).resolve()
    scope_dir = (root_real / self_cg.lstrip("/")).resolve()
    if not scope_dir.is_relative_to(root_real) or not scope_dir.is_dir():
        return False, f"Scope cgroup directory invalid or missing: {scope_dir}", info
    info["scope_dir"] = str(scope_dir)

    swap_max = read_cgroup_value(scope_dir, "memory.swap.max")
    mem_max = read_cgroup_value(scope_dir, "memory.max")
    mem_high = read_cgroup_value(scope_dir, "memory.high")
    info["memory_swap_max"] = swap_max
    info["memory_max"] = mem_max
    info["memory_high"] = mem_high

    if swap_max != "0":
        return (
            False,
            f"Fail-closed: scope memory.swap.max={swap_max!r} (must be '0')",
            info,
        )
    if mem_max is None or mem_max == "max":
        return (
            False,
            f"Fail-closed: scope memory.max={mem_max!r} (must be bounded)",
            info,
        )
    try:
        mem_max_int = int(mem_max)
    except ValueError:
        return False, f"Fail-closed: non-integer scope memory.max={mem_max!r}", info
    if mem_max_int <= 0:
        return False, f"Fail-closed: non-positive scope memory.max={mem_max_int}", info
    if expected_memory_max is not None and mem_max_int > expected_memory_max:
        return (
            False,
            f"Fail-closed: scope memory.max={mem_max_int} exceeds expected {expected_memory_max}",
            info,
        )

    if expected_memory_high is not None:
        if mem_high is None or mem_high == "max":
            return (
                False,
                f"Fail-closed: scope memory.high={mem_high!r} (expected <= {expected_memory_high})",
                info,
            )
        try:
            mem_high_int = int(mem_high)
        except ValueError:
            return False, f"Fail-closed: non-integer scope memory.high={mem_high!r}", info
        if mem_high_int <= 0 or mem_high_int > expected_memory_high + 4096:
            return (
                False,
                f"Fail-closed: scope memory.high={mem_high_int} exceeds expected {expected_memory_high}",
                info,
            )

    return True, "ok", info


# ---------------------------------------------------------------------------
# Guardian daemon loop
# ---------------------------------------------------------------------------


class GuardianDaemon:
    """Main sampling, telemetry, and kill-on-trigger daemon."""

    def __init__(
        self,
        config: GuardianConfig,
        slice_rel_path: str,
        kill_fn: Callable[[int, int], None] | None = None,
    ) -> None:
        self.config = config
        self.slice_rel_path = validate_slice_rel_path(slice_rel_path, config.slice_name)
        self.evaluator = TriggerEvaluator(config)
        self.kill_fn = kill_fn
        self.running = False
        self.latest_abort_path: str | None = None
        self._last_telemetry_mono: float = -1e9
        self._last_step_mono: float | None = None
        self.started_at_wall: float = time.time()

    def _assert_not_inside_test_slice(self) -> None:
        try:
            self_cg = parse_proc_cgroup_v2(
                (Path(self.config.proc_root) / "self" / "cgroup").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return
        if is_cgroup_within_slice(self_cg, self.slice_rel_path, self.config.slice_name):
            raise RuntimeError(
                f"Refusing to run guardian daemon inside {self.config.slice_name} "
                f"(self cgroup={self_cg!r}): killing the slice would kill the guardian."
            )

    def _get_slice_dir_if_exists(self) -> Path | None:
        try:
            return resolve_verified_slice_dir(
                self.config.cgroup_root, self.slice_rel_path, self.config.slice_name
            )
        except (OSError, ValueError):
            return None

    def step(self, sample: Sample | None = None) -> TriggerDecision:
        """Run one sampling + evaluation + telemetry/kill step."""
        if sample is None:
            sample = read_sample(proc_root=self.config.proc_root)

        loop_gap_sec: float | None = None
        if self._last_step_mono is not None:
            loop_gap_sec = max(0.0, sample.mono_ts - self._last_step_mono)
        self._last_step_mono = sample.mono_ts

        slice_dir = self._get_slice_dir_if_exists()
        slice_mem_current = read_slice_memory_current(slice_dir)
        cgroup_stats = scan_slice_cgroup_anon(slice_dir, self.config.slice_name)
        decision = self.evaluator.evaluate(
            sample, cgroup_stats=cgroup_stats, loop_gap_sec=loop_gap_sec
        )

        if decision.newly_triggered:
            kill_report = kill_test_slice(
                cgroup_root=self.config.cgroup_root,
                slice_rel_path=self.slice_rel_path,
                slice_name=self.config.slice_name,
                proc_root=self.config.proc_root,
                kill_fn=self.kill_fn,
            )
            residual_files = detect_residual_backing_files(self.config.residual_scan_dirs)
            abort_record = {
                "source": "guardian_daemon",
                "ts_utc": utc_now_iso(sample.wall_ts),
                "ts_epoch": sample.wall_ts,
                "guardian_pid": os.getpid(),
                "slice_name": self.config.slice_name,
                "slice_rel_path": self.slice_rel_path,
                "reasons": decision.reasons,
                "baseline": asdict(self.evaluator.baseline) if self.evaluator.baseline else None,
                "trigger_sample": asdict(sample),
                "metrics": decision.metrics,
                "slice_memory_current_bytes": slice_mem_current,
                "kill_report": asdict(kill_report),
                "residual_backing_files": residual_files,
                "config": asdict(self.config),
            }
            stamp = datetime.fromtimestamp(sample.wall_ts, tz=timezone.utc).strftime(
                "%Y%m%dT%H%M%SZ"
            )
            abort_file = self.config.state_path / f"abort-{stamp}-{os.getpid()}.json"
            atomic_write_json(abort_file, abort_record)
            atomic_write_json(self.config.latest_abort_path, abort_record)
            self.latest_abort_path = str(abort_file)
            print(
                f"[ABORT] {abort_record['ts_utc']} reasons={decision.reasons} "
                f"kill_method={kill_report.method} record={abort_file}",
                file=sys.stderr,
                flush=True,
            )
            if residual_files:
                print(
                    f"[WARN] residual dummy_load backing files detected (not auto-deleted): "
                    f"{[f['path'] for f in residual_files]}",
                    file=sys.stderr,
                    flush=True,
                )

        # Write telemetry JSONL at configured interval or whenever triggered
        telemetry_due = (
            decision.newly_triggered
            or (sample.mono_ts - self._last_telemetry_mono) * 1000.0
            >= self.config.telemetry_interval_ms
        )
        if telemetry_due:
            self._last_telemetry_mono = sample.mono_ts
            self.config.state_path.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts_utc": utc_now_iso(sample.wall_ts),
                "ts_epoch": sample.wall_ts,
                "mem_available_bytes": sample.mem_available_bytes,
                "swap_used_bytes": sample.swap_used_bytes,
                "swap_delta_bytes": decision.metrics["swap_delta_bytes"],
                "pswpout_pages": sample.pswpout_pages,
                "pswpout_1s_pages": decision.metrics["pswpout_1s_pages"],
                "pswpout_rate_per_sec": decision.metrics["pswpout_rate_per_sec"],
                "slice_memory_current_bytes": slice_mem_current,
                "max_cgroup_anon_ratio": decision.metrics["max_cgroup_anon_ratio"],
                "max_cgroup_high_events": decision.metrics["max_cgroup_high_events"],
                "max_cgroup_oom_kill_events": decision.metrics["max_cgroup_oom_kill_events"],
                "loop_gap_sec": decision.metrics["loop_gap_sec"],
                "drop_rate_bps": decision.metrics["drop_rate_bps"],
                "predicted_mem_available_bytes": decision.metrics[
                    "predicted_mem_available_bytes"
                ],
                "latched": decision.latched,
                "triggered_reasons": decision.reasons,
            }
            with self.config.telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fh.flush()

        # Update heartbeat atomically on every sample (keeps age well under 1s)
        hb_payload = {
            "pid": os.getpid(),
            "started_at_wall": self.started_at_wall,
            "ts_utc": utc_now_iso(sample.wall_ts),
            "timestamp_wall": sample.wall_ts,
            "timestamp_mono": sample.mono_ts,
            "slice_name": self.config.slice_name,
            "slice_rel_path": self.slice_rel_path,
            "sample_interval_ms": self.config.sample_interval_ms,
            "latched": decision.latched,
            "latch_reasons": self.evaluator.latch_reasons,
            "baseline": asdict(self.evaluator.baseline) if self.evaluator.baseline else None,
            "latest_metrics": decision.metrics,
            "slice_memory_current_bytes": slice_mem_current,
            "latest_abort_path": self.latest_abort_path,
        }
        atomic_write_json(self.config.heartbeat_path, hb_payload)
        return decision

    def run_forever(self) -> int:
        self._assert_not_inside_test_slice()
        try:
            self.config.undertaker_latch_path.unlink(missing_ok=True)
        except OSError:
            pass
        self.running = True

        def _handle_stop(_signum: int, _frame: Any) -> None:
            self.running = False

        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)

        interval_sec = self.config.sample_interval_ms / 1000.0
        print(
            f"[GUARDIAN] started pid={os.getpid()} slice={self.slice_rel_path} "
            f"interval={self.config.sample_interval_ms}ms state_dir={self.config.state_path}",
            file=sys.stderr,
            flush=True,
        )
        while self.running:
            t_start = time.monotonic()
            self.step()
            elapsed = time.monotonic() - t_start
            sleep_for = interval_sec - elapsed
            if sleep_for > 0:
                time.sleep(sleep_for)
        return 0


# ---------------------------------------------------------------------------
# H2: Independent minimal watchdog (Undertaker)
# ---------------------------------------------------------------------------


class Undertaker:
    """Independent minimal watchdog that kills swarm-test.slice if the guardian daemon
    stalls (stale heartbeat) or dies (PID gone) while test workloads are active.

    Protected against double-launch via an exclusive non-blocking flock on
    <state_dir>/undertaker.lock.
    """

    def __init__(
        self,
        config: GuardianConfig,
        slice_rel_path: str,
        kill_fn: Callable[[int, int], None] | None = None,
        pid_alive_fn: Callable[[int], bool] = is_pid_alive,
    ) -> None:
        self.config = config
        self.slice_rel_path = validate_slice_rel_path(slice_rel_path, config.slice_name)
        self.kill_fn = kill_fn
        self.pid_alive_fn = pid_alive_fn
        self.running = False
        self.latched = False
        self.latest_abort_path: str | None = None
        self._lock_fd: int | None = None

    def _assert_not_inside_test_slice(self) -> None:
        try:
            self_cg = parse_proc_cgroup_v2(
                (Path(self.config.proc_root) / "self" / "cgroup").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return
        if is_cgroup_within_slice(self_cg, self.slice_rel_path, self.config.slice_name):
            raise RuntimeError(
                f"Refusing to run undertaker inside {self.config.slice_name} "
                f"(self cgroup={self_cg!r}): killing the slice would kill undertaker."
            )

    def acquire_lock(self) -> None:
        """Acquire exclusive non-blocking lock to prevent duplicate undertaker instances."""
        self.config.state_path.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.config.undertaker_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise RuntimeError(
                    f"Another undertaker instance is already running (lock: {self.config.undertaker_lock_path})"
                ) from exc
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        self._lock_fd = fd

    def release_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def _get_slice_dir_if_exists(self) -> Path | None:
        try:
            return resolve_verified_slice_dir(
                self.config.cgroup_root, self.slice_rel_path, self.config.slice_name
            )
        except (OSError, ValueError):
            return None

    def _fire_kill(
        self,
        reasons: list[str],
        now_wall: float,
        active_pids: list[int],
        hb_data: dict[str, Any] | None,
        slice_mem_current: int | None,
    ) -> dict[str, Any]:
        kill_report = kill_test_slice(
            cgroup_root=self.config.cgroup_root,
            slice_rel_path=self.slice_rel_path,
            slice_name=self.config.slice_name,
            proc_root=self.config.proc_root,
            kill_fn=self.kill_fn,
        )
        residual_files = detect_residual_backing_files(
            self.config.residual_scan_dirs, pid_alive_fn=self.pid_alive_fn
        )
        abort_record = {
            "source": "undertaker",
            "ts_utc": utc_now_iso(now_wall),
            "ts_epoch": now_wall,
            "undertaker_pid": os.getpid(),
            "slice_name": self.config.slice_name,
            "slice_rel_path": self.slice_rel_path,
            "reasons": reasons,
            "active_pids_before_kill": active_pids,
            "last_heartbeat": hb_data,
            "slice_memory_current_bytes": slice_mem_current,
            "kill_report": asdict(kill_report),
            "residual_backing_files": residual_files,
            "config": asdict(self.config),
        }
        stamp = datetime.fromtimestamp(now_wall, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        abort_file = self.config.state_path / f"abort-{stamp}-undertaker-{os.getpid()}.json"
        atomic_write_json(abort_file, abort_record)
        atomic_write_json(self.config.latest_abort_path, abort_record)
        atomic_write_json(
            self.config.undertaker_latch_path,
            {
                "latched": True,
                "ts_utc": abort_record["ts_utc"],
                "ts_epoch": now_wall,
                "undertaker_pid": os.getpid(),
                "reasons": reasons,
                "abort_record_path": str(abort_file),
            },
        )
        self.latest_abort_path = str(abort_file)
        self.latched = True
        print(
            f"[UNDERTAKER-ABORT] {abort_record['ts_utc']} reasons={reasons} "
            f"kill_method={kill_report.method} active_pids={len(active_pids)} record={abort_file}",
            file=sys.stderr,
            flush=True,
        )
        if residual_files:
            print(
                f"[WARN] residual dummy_load backing files detected (not auto-deleted): "
                f"{[f['path'] for f in residual_files]}",
                file=sys.stderr,
                flush=True,
            )
        return {
            "action": "killed",
            "reasons": reasons,
            "kill_report": asdict(kill_report),
            "abort_file": str(abort_file),
        }

    def check_once(self, now_wall: float | None = None) -> dict[str, Any]:
        """Perform one watchdog inspection pass."""
        now = time.time() if now_wall is None else now_wall
        if self.latched:
            return {"action": "latched"}

        slice_dir = self._get_slice_dir_if_exists()
        active_pids = list_slice_active_pids(slice_dir)
        slice_mem_current = read_slice_memory_current(slice_dir)

        hb_path = self.config.heartbeat_path
        hb_data: dict[str, Any] | None = None
        hb_error: str | None = None
        if hb_path.is_file():
            try:
                raw = json.loads(hb_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    hb_data = raw
                else:
                    hb_error = "malformed_heartbeat_json"
            except (OSError, json.JSONDecodeError) as exc:
                hb_error = f"heartbeat_read_error: {exc}"
        else:
            hb_error = "heartbeat_missing"

        if hb_data is None:
            if active_pids:
                return self._fire_kill(
                    reasons=[f"undertaker_{hb_error}_with_active_workload (pids={active_pids})"],
                    now_wall=now,
                    active_pids=active_pids,
                    hb_data=None,
                    slice_mem_current=slice_mem_current,
                )
            return {"action": "waiting_for_heartbeat", "active_pids": 0}

        if bool(hb_data.get("latched", False)):
            return {"action": "daemon_already_latched", "active_pids": len(active_pids)}

        ts_wall = hb_data.get("timestamp_wall")
        pid = hb_data.get("pid")
        if not isinstance(ts_wall, (int, float)) or not isinstance(pid, int):
            if active_pids:
                return self._fire_kill(
                    reasons=["undertaker_heartbeat_invalid_fields_with_active_workload"],
                    now_wall=now,
                    active_pids=active_pids,
                    hb_data=hb_data,
                    slice_mem_current=slice_mem_current,
                )
            return {"action": "invalid_heartbeat_idle", "active_pids": 0}

        age = now - float(ts_wall)
        daemon_alive = bool(self.pid_alive_fn(pid))
        reasons: list[str] = []
        if not daemon_alive:
            reasons.append(f"undertaker_daemon_dead: pid={pid}")
        if age >= self.config.undertaker_heartbeat_timeout_sec:
            reasons.append(
                f"undertaker_heartbeat_stale: age={age:.3f}s "
                f">= timeout={self.config.undertaker_heartbeat_timeout_sec:.3f}s"
            )

        if not reasons:
            return {
                "action": "ok",
                "age_sec": round(age, 4),
                "daemon_pid": pid,
                "active_pids": len(active_pids),
            }

        if not active_pids:
            return {
                "action": "idle_unhealthy",
                "reasons": reasons,
                "active_pids": 0,
            }

        return self._fire_kill(
            reasons=reasons,
            now_wall=now,
            active_pids=active_pids,
            hb_data=hb_data,
            slice_mem_current=slice_mem_current,
        )

    def run_forever(self) -> int:
        self._assert_not_inside_test_slice()
        self.acquire_lock()
        self.running = True

        def _handle_stop(_signum: int, _frame: Any) -> None:
            self.running = False

        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)

        interval_sec = self.config.undertaker_poll_interval_ms / 1000.0
        print(
            f"[UNDERTAKER] started pid={os.getpid()} slice={self.slice_rel_path} "
            f"timeout={self.config.undertaker_heartbeat_timeout_sec}s "
            f"poll={self.config.undertaker_poll_interval_ms}ms state_dir={self.config.state_path}",
            file=sys.stderr,
            flush=True,
        )
        try:
            while self.running:
                t_start = time.monotonic()
                self.check_once()
                elapsed = time.monotonic() - t_start
                sleep_for = interval_sec - elapsed
                if sleep_for > 0:
                    time.sleep(sleep_for)
        finally:
            self.release_lock()
        return 0


# ---------------------------------------------------------------------------
# Fail-closed launcher (`run` and `_exec-in-scope`)
# ---------------------------------------------------------------------------


def fail_closed_preflight(
    config: GuardianConfig,
    now_wall: float | None = None,
    pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> tuple[bool, str, dict[str, Any]]:
    """Pre-flight checks before launching a scoped workload."""
    ok, msg, hb = check_heartbeat(config, now_wall=now_wall, pid_alive_fn=pid_alive_fn)
    if not ok or hb is None:
        return False, f"Preflight failed (heartbeat): {msg}", {}

    # Check if undertaker latched more recently than the current daemon started
    if config.undertaker_latch_path.is_file():
        try:
            ulatch = json.loads(config.undertaker_latch_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ulatch = None
        if isinstance(ulatch, dict) and bool(ulatch.get("latched", False)):
            latch_ts = float(ulatch.get("ts_epoch", 0.0))
            daemon_started = float(hb.get("started_at_wall", 0.0))
            if latch_ts >= daemon_started:
                return (
                    False,
                    f"Preflight failed: undertaker is LATCHED ({ulatch.get('reasons')}); "
                    "restart guardian daemon and clear latch before launching new workloads",
                    {},
                )

    slice_rel = hb.get("slice_rel_path")
    if not isinstance(slice_rel, str):
        return False, "Preflight failed: heartbeat missing slice_rel_path", {}

    try:
        slice_dir = resolve_verified_slice_dir(config.cgroup_root, slice_rel, config.slice_name)
    except (OSError, ValueError) as exc:
        return False, f"Preflight failed (slice): {exc}", {}

    slice_swap_max = read_cgroup_value(slice_dir, "memory.swap.max")
    if slice_swap_max != "0":
        return (
            False,
            f"Preflight failed: slice {config.slice_name} memory.swap.max={slice_swap_max!r} (expected '0')",
            {},
        )

    return (
        True,
        "ok",
        {
            "slice_rel_path": slice_rel,
            "slice_dir": str(slice_dir),
            "heartbeat": hb,
        },
    )


def cmd_run(args: argparse.Namespace, config: GuardianConfig) -> int:
    command: list[str] = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("Error: no workload command specified after '--'", file=sys.stderr)
        return 2

    memory_max_bytes = (
        parse_size_bytes(args.memory_max)
        if args.memory_max
        else config.default_scope_memory_max_bytes
    )

    if getattr(args, "no_memory_high", False):
        high_ratio: float | None = None
    elif getattr(args, "memory_high_ratio", None) is not None:
        high_ratio = float(args.memory_high_ratio)
    else:
        high_ratio = config.scope_memory_high_ratio

    memory_high_bytes = compute_memory_high_bytes(memory_max_bytes, high_ratio)

    ok, msg, preflight = fail_closed_preflight(config)
    if not ok:
        print(f"[FAIL-CLOSED] {msg}", file=sys.stderr)
        return 1

    slice_rel = preflight["slice_rel_path"]
    unit_name = args.unit or f"swarm-test-{int(time.time())}-{os.getpid()}.scope"
    if not unit_name.endswith(".scope"):
        unit_name += ".scope"

    guardian_script = str(Path(__file__).resolve())
    trampoline_cmd = [
        sys.executable,
        guardian_script,
        "_exec-in-scope",
        "--slice-rel-path",
        slice_rel,
        "--expected-memory-max",
        str(memory_max_bytes),
    ]
    if memory_high_bytes is not None:
        trampoline_cmd.extend(["--expected-memory-high", str(memory_high_bytes)])
    if args.config:
        trampoline_cmd.extend(["--config", str(Path(args.config).resolve())])
    trampoline_cmd.append("--")
    trampoline_cmd.extend(command)

    systemd_run_cmd = [
        "systemd-run",
        "--user",
        "--scope",
        f"--slice={config.slice_name}",
        f"--unit={unit_name}",
        "-p",
        "MemoryAccounting=yes",
        "-p",
        f"MemoryMax={memory_max_bytes}",
        "-p",
        "MemorySwapMax=0",
    ]
    if memory_high_bytes is not None:
        systemd_run_cmd.extend(["-p", f"MemoryHigh={memory_high_bytes}"])
    systemd_run_cmd.extend(["--", *trampoline_cmd])

    try:
        result = subprocess.run(systemd_run_cmd, check=False)
        return result.returncode
    finally:
        # Ensure scope is cleaned up if it somehow lingered after trampoline failure
        subprocess.run(
            ["systemctl", "--user", "stop", unit_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def cmd_exec_in_scope(
    args: argparse.Namespace,
    config: GuardianConfig,
    exec_fn: Callable[[str, list[str]], None] = os.execvp,
    now_wall: float | None = None,
    pid_alive_fn: Callable[[int], bool] = is_pid_alive,
) -> int:
    """Internal trampoline: verify scope memory.swap.max=0 before exec'ing workload."""
    command: list[str] = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("[FAIL-CLOSED] _exec-in-scope: empty command", file=sys.stderr)
        return 78

    ok_hb, msg_hb, _ = check_heartbeat(config, now_wall=now_wall, pid_alive_fn=pid_alive_fn)
    if not ok_hb:
        print(f"[FAIL-CLOSED] scope launch aborted (heartbeat): {msg_hb}", file=sys.stderr)
        return 78

    ok_cg, msg_cg, _ = verify_scope_cgroup(
        cgroup_root=config.cgroup_root,
        proc_root=config.proc_root,
        slice_name=config.slice_name,
        slice_rel_path=args.slice_rel_path,
        expected_memory_max=args.expected_memory_max,
        expected_memory_high=getattr(args, "expected_memory_high", None),
    )
    if not ok_cg:
        print(f"[FAIL-CLOSED] scope launch aborted (cgroup): {msg_cg}", file=sys.stderr)
        return 78

    exec_fn(command[0], command)
    return 0


def cmd_status(args: argparse.Namespace, config: GuardianConfig) -> int:
    ok_hb, msg_hb, hb = check_heartbeat(config)
    now = time.time()
    hb_age = None
    if hb and isinstance(hb.get("timestamp_wall"), (int, float)):
        hb_age = round(now - float(hb["timestamp_wall"]), 3)

    slice_info: dict[str, Any] = {}
    slice_rel = hb.get("slice_rel_path") if hb else None
    if isinstance(slice_rel, str):
        try:
            slice_dir = resolve_verified_slice_dir(
                config.cgroup_root, slice_rel, config.slice_name
            )
            slice_info = {
                "exists": True,
                "slice_dir": str(slice_dir),
                "memory_current": read_cgroup_value(slice_dir, "memory.current"),
                "memory_max": read_cgroup_value(slice_dir, "memory.max"),
                "memory_swap_max": read_cgroup_value(slice_dir, "memory.swap.max"),
            }
        except (OSError, ValueError) as exc:
            slice_info = {"exists": False, "error": str(exc)}

    latest_abort = None
    if config.latest_abort_path.is_file():
        try:
            latest_abort = json.loads(config.latest_abort_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            latest_abort = None

    report = {
        "guardian_ready": ok_hb,
        "heartbeat_status": msg_hb,
        "heartbeat_age_sec": hb_age,
        "heartbeat": hb,
        "slice": slice_info,
        "latest_abort": latest_abort,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok_hb else 1

    print(f"Guardian ready   : {ok_hb} ({msg_hb})")
    if hb:
        print(f"Daemon PID       : {hb.get('pid')}")
        print(f"Latched          : {hb.get('latched')}")
        if hb.get("latch_reasons"):
            print(f"Latch reasons    : {hb.get('latch_reasons')}")
        metrics = hb.get("latest_metrics") or {}
        print(f"MemAvailable     : {format_bytes(metrics.get('mem_available_bytes'))}")
        print(f"SwapUsed         : {format_bytes(metrics.get('swap_used_bytes'))}")
        print(f"SwapDelta        : {format_bytes(metrics.get('swap_delta_bytes'))}")
        print(
            f"pswpout (1s)     : {metrics.get('pswpout_1s_pages')} pages "
            f"({metrics.get('pswpout_rate_per_sec')} pages/s)"
        )
        print(f"Slice mem.current: {format_bytes(hb.get('slice_memory_current_bytes'))}")
        max_anon_target = metrics.get("max_cgroup_anon_target")
        if isinstance(max_anon_target, dict):
            total_b = max_anon_target.get("total_bytes")
            if total_b is None:
                total_b = max_anon_target.get("anon_bytes")
            ratio_val = max_anon_target.get("ratio", max_anon_target.get("anon_ratio", 0.0))
            print(
                f"Max cgroup a+shm : {max_anon_target.get('cgroup')} "
                f"anon={format_bytes(max_anon_target.get('anon_bytes'))} + "
                f"shmem={format_bytes(max_anon_target.get('shmem_bytes', 0))} = "
                f"{format_bytes(total_b)} / "
                f"{format_bytes(max_anon_target.get('memory_max_bytes'))} "
                f"({float(ratio_val) * 100:.1f}%)"
            )
    if slice_info:
        print(f"Slice status     : {slice_info}")
    if latest_abort:
        print(
            f"Latest abort     : {latest_abort.get('ts_utc')} "
            f"reasons={latest_abort.get('reasons')}"
        )
    return 0 if ok_hb else 1


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def load_config(config_path: str | None) -> GuardianConfig:
    if config_path:
        return GuardianConfig.from_file(config_path)
    return GuardianConfig()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="guardian.py",
        description="Testside Resource Guardian for safe test execution alongside production inference.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_setup = sub.add_parser("setup-slice", help="Create and start user swarm-test.slice")
    p_setup.add_argument("--config", help="Path to JSON config file")
    p_setup.add_argument("--memory-max", help="Override slice MemoryMax (e.g. 32G)")

    p_daemon = sub.add_parser("daemon", help="Run the guardian monitoring daemon")
    p_daemon.add_argument("--config", help="Path to JSON config file")
    p_daemon.add_argument(
        "--slice-cgroup",
        help="Explicit cgroup v2 relative path for test slice (auto-discovered if omitted)",
    )

    p_undertaker = sub.add_parser(
        "undertaker",
        help="Run independent minimal watchdog that kills test slice on daemon stall/death",
    )
    p_undertaker.add_argument("--config", help="Path to JSON config file")
    p_undertaker.add_argument(
        "--slice-cgroup",
        help="Explicit cgroup v2 relative path for test slice (auto-discovered if omitted)",
    )
    p_undertaker.add_argument(
        "--heartbeat-timeout",
        type=float,
        default=None,
        help="Override heartbeat staleness timeout in seconds (default: 1.5)",
    )
    p_undertaker.add_argument(
        "--poll-interval-ms",
        type=int,
        default=None,
        help="Override undertaker polling interval in ms (default: 100)",
    )

    p_run = sub.add_parser("run", help="Fail-closed launch of a workload inside swarm-test.slice")
    p_run.add_argument("--config", help="Path to JSON config file")
    p_run.add_argument("--memory-max", help="Per-scope MemoryMax (e.g. 8G)")
    p_run.add_argument(
        "--memory-high-ratio",
        type=float,
        default=None,
        help="Per-scope MemoryHigh ratio of MemoryMax in (0, 1) (default: 0.75)",
    )
    p_run.add_argument(
        "--no-memory-high",
        action="store_true",
        help="Disable per-scope MemoryHigh throttling",
    )
    p_run.add_argument("--unit", help="Custom systemd scope unit name")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="Command to run (after --)")

    p_status = sub.add_parser("status", help="Show guardian and test slice status")
    p_status.add_argument("--config", help="Path to JSON config file")
    p_status.add_argument("--json", action="store_true", help="Output JSON")

    p_exec = sub.add_parser("_exec-in-scope", help=argparse.SUPPRESS)
    p_exec.add_argument("--config", help="Path to JSON config file")
    p_exec.add_argument("--slice-rel-path", required=True)
    p_exec.add_argument("--expected-memory-max", type=int, default=None)
    p_exec.add_argument("--expected-memory-high", type=int, default=None)
    p_exec.add_argument("command", nargs=argparse.REMAINDER)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config(getattr(args, "config", None))

    if args.subcommand == "setup-slice":
        if args.memory_max:
            config.slice_memory_max_bytes = parse_size_bytes(args.memory_max)
            config.validate()
        info = setup_user_slice(config)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "daemon":
        slice_rel = (
            validate_slice_rel_path(args.slice_cgroup, config.slice_name)
            if args.slice_cgroup
            else discover_slice_rel_path(
                config.slice_name,
                cgroup_root=config.cgroup_root,
                proc_root=config.proc_root,
            )
        )
        daemon = GuardianDaemon(config, slice_rel_path=slice_rel)
        return daemon.run_forever()

    if args.subcommand == "undertaker":
        if args.heartbeat_timeout is not None:
            config.undertaker_heartbeat_timeout_sec = args.heartbeat_timeout
        if args.poll_interval_ms is not None:
            config.undertaker_poll_interval_ms = args.poll_interval_ms
        config.validate()
        slice_rel = (
            validate_slice_rel_path(args.slice_cgroup, config.slice_name)
            if args.slice_cgroup
            else discover_slice_rel_path(
                config.slice_name,
                cgroup_root=config.cgroup_root,
                proc_root=config.proc_root,
            )
        )
        ut = Undertaker(config, slice_rel_path=slice_rel)
        try:
            return ut.run_forever()
        except RuntimeError as exc:
            print(f"[UNDERTAKER] {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "run":
        return cmd_run(args, config)

    if args.subcommand == "status":
        return cmd_status(args, config)

    if args.subcommand == "_exec-in-scope":
        return cmd_exec_in_scope(args, config)

    parser.error(f"Unknown subcommand: {args.subcommand}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
