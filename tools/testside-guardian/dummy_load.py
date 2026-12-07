#!/usr/bin/env python3
"""Dummy memory load generator for verifying testside guardian.

Supports three allocation modes:
- anon : anonymous private memory via mmap(-1, size)
- shmem: shared memory backed by /dev/shm (simulating resident-budget shmem)
- file : file-backed MAP_SHARED mmap (dirtying page cache)

Touches every OS page (4096 bytes) so memory is actually faulted in,
paces allocation to the requested MiB/s rate, prints progress, and
self-terminates cleanly upon reaching the hard cap.

Python 3.12+ standard library only.
"""

from __future__ import annotations

import argparse
import mmap
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

MIB = 1024 * 1024
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def touch_pages(
    buf: mmap.mmap,
    size: int,
    page_size: int = PAGE_SIZE,
    offset: int = 0,
) -> int:
    """Write one non-zero byte to every page in buf[offset:offset+size] to force physical allocation."""
    pages_touched = 0
    end = offset + size
    for pos in range(offset, end, page_size):
        buf[pos] = 0xA5
        pages_touched += 1
    if size > 0:
        buf[end - 1] = 0x5A
    return pages_touched


def create_mapping(
    mode: str,
    size_bytes: int,
    work_dir: Path | None,
    created_files: list[Path],
) -> mmap.mmap:
    """Create a single demand-paged mmap covering size_bytes for the requested mode.

    For shmem/file modes, the backing file is sparse (ftruncate does not fault
    pages until touched) and the opened fd is closed immediately after mmap()
    succeeds. Using a single mapping avoids CPython mmap's internal dup(fd)
    exhausting RLIMIT_NOFILE across many small chunks.
    """
    if mode == "anon":
        return mmap.mmap(-1, size_bytes, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)

    if mode == "shmem":
        base_dir = work_dir if work_dir is not None else Path("/dev/shm")
        base_dir.mkdir(parents=True, exist_ok=True)
        path = base_dir / f"dummy_load_shmem_{os.getpid()}.bin"
    elif mode == "file":
        base_dir = work_dir if work_dir is not None else Path(tempfile.gettempdir())
        base_dir.mkdir(parents=True, exist_ok=True)
        path = base_dir / f"dummy_load_file_{os.getpid()}.bin"
    else:
        raise ValueError(f"Unsupported mode: {mode!r}")

    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    created_files.append(path)
    try:
        os.ftruncate(fd, size_bytes)
        return mmap.mmap(fd, size_bytes, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)
    finally:
        os.close(fd)


def run_load(
    mode: str,
    rate_mib_per_sec: float,
    cap_mib: float,
    chunk_mib: float = 4.0,
    hold_sec: float = 0.0,
    work_dir: str | Path | None = None,
    quiet: bool = False,
) -> dict[str, float | int | str]:
    """Run paced memory allocation until hard cap_mib is reached, then exit cleanly."""
    if mode not in ("anon", "shmem", "file"):
        raise ValueError(f"Invalid mode {mode!r}; expected anon, shmem, or file")
    if rate_mib_per_sec <= 0:
        raise ValueError("rate_mib_per_sec must be > 0")
    if cap_mib <= 0:
        raise ValueError("cap_mib must be > 0")
    if chunk_mib <= 0:
        raise ValueError("chunk_mib must be > 0")
    if hold_sec < 0:
        raise ValueError("hold_sec must be >= 0")

    cap_bytes = max(PAGE_SIZE, int(cap_mib * MIB))
    chunk_bytes = max(PAGE_SIZE, min(cap_bytes, int(chunk_mib * MIB)))
    # Align chunk_bytes to page size
    chunk_bytes = ((chunk_bytes + PAGE_SIZE - 1) // PAGE_SIZE) * PAGE_SIZE
    rate_bytes_per_sec = rate_mib_per_sec * MIB
    resolved_dir = Path(work_dir) if work_dir is not None else None

    mappings: list[mmap.mmap] = []
    created_files: list[Path] = []
    stop_requested = False

    def _handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    allocated_bytes = 0
    total_pages_touched = 0
    t_start = time.monotonic()

    try:
        buf = create_mapping(
            mode=mode,
            size_bytes=cap_bytes,
            work_dir=resolved_dir,
            created_files=created_files,
        )
        mappings.append(buf)

        while allocated_bytes < cap_bytes and not stop_requested:
            remaining = cap_bytes - allocated_bytes
            this_size = min(chunk_bytes, remaining)
            total_pages_touched += touch_pages(buf, this_size, offset=allocated_bytes)
            allocated_bytes += this_size

            elapsed = time.monotonic() - t_start
            actual_rate_mib = (allocated_bytes / MIB) / elapsed if elapsed > 0 else 0.0
            if not quiet:
                print(
                    f"[dummy_load] mode={mode} allocated={allocated_bytes / MIB:.2f}/"
                    f"{cap_bytes / MIB:.2f} MiB pages={total_pages_touched} "
                    f"elapsed={elapsed:.2f}s rate={actual_rate_mib:.2f} MiB/s",
                    flush=True,
                )

            target_elapsed = allocated_bytes / rate_bytes_per_sec
            sleep_for = target_elapsed - (time.monotonic() - t_start)
            if sleep_for > 0 and allocated_bytes < cap_bytes and not stop_requested:
                time.sleep(sleep_for)

        if hold_sec > 0 and not stop_requested:
            if not quiet:
                print(
                    f"[dummy_load] cap reached ({allocated_bytes / MIB:.2f} MiB), "
                    f"holding for {hold_sec:.2f}s",
                    flush=True,
                )
            deadline = time.monotonic() + hold_sec
            while time.monotonic() < deadline and not stop_requested:
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

        total_elapsed = time.monotonic() - t_start
        if not quiet:
            print(
                f"[dummy_load] done mode={mode} allocated={allocated_bytes / MIB:.2f} MiB "
                f"elapsed={total_elapsed:.2f}s stopped_early={stop_requested}",
                flush=True,
            )
        return {
            "mode": mode,
            "allocated_bytes": allocated_bytes,
            "pages_touched": total_pages_touched,
            "elapsed_sec": round(total_elapsed, 4),
            "stopped_early": stop_requested,
        }
    finally:
        for buf in mappings:
            try:
                buf.close()
            except Exception:
                pass
        for path in created_files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dummy_load.py",
        description="Verification dummy memory load generator (anon / shmem / file).",
    )
    parser.add_argument(
        "--mode",
        choices=("anon", "shmem", "file"),
        required=True,
        help="Allocation mode: anon, shmem (/dev/shm), or file (MAP_SHARED)",
    )
    parser.add_argument(
        "--rate-mib-per-sec",
        type=float,
        required=True,
        help="Target allocation rate in MiB/s",
    )
    parser.add_argument(
        "--cap-mib",
        type=float,
        required=True,
        help="Hard allocation cap in MiB (self-exits upon reaching cap)",
    )
    parser.add_argument(
        "--chunk-mib",
        type=float,
        default=4.0,
        help="Chunk size in MiB per allocation step (default: 4.0)",
    )
    parser.add_argument(
        "--hold-sec",
        type=float,
        default=0.0,
        help="Optional seconds to hold memory at cap before exiting (default: 0.0)",
    )
    parser.add_argument(
        "--dir",
        default=None,
        help="Optional backing directory override for shmem/file modes",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    run_load(
        mode=args.mode,
        rate_mib_per_sec=args.rate_mib_per_sec,
        cap_mib=args.cap_mib,
        chunk_mib=args.chunk_mib,
        hold_sec=args.hold_sec,
        work_dir=args.dir,
        quiet=args.quiet,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
