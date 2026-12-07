"""Unit tests for dummy_load.py (anon / shmem / file modes)."""

from __future__ import annotations

from pathlib import Path
import os
import tempfile
import unittest
from unittest import mock

import dummy_load


class TestDummyLoad(unittest.TestCase):
    def test_anon_mode_touches_pages_and_exits_at_cap(self) -> None:
        res = dummy_load.run_load(
            mode="anon",
            rate_mib_per_sec=200.0,
            cap_mib=2.0,
            chunk_mib=1.0,
            quiet=True,
        )
        self.assertEqual(res["mode"], "anon")
        self.assertEqual(res["allocated_bytes"], 2 * dummy_load.MIB)
        self.assertEqual(res["pages_touched"], (2 * dummy_load.MIB) // dummy_load.PAGE_SIZE)
        self.assertFalse(res["stopped_early"])

    def test_shmem_mode_touches_pages_and_cleans_up_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            res = dummy_load.run_load(
                mode="shmem",
                rate_mib_per_sec=200.0,
                cap_mib=2.0,
                chunk_mib=1.0,
                work_dir=work_dir,
                quiet=True,
            )
            self.assertEqual(res["mode"], "shmem")
            self.assertEqual(res["allocated_bytes"], 2 * dummy_load.MIB)
            self.assertEqual(list(work_dir.iterdir()), [])

    def test_file_mode_touches_pages_and_cleans_up_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            res = dummy_load.run_load(
                mode="file",
                rate_mib_per_sec=200.0,
                cap_mib=2.0,
                chunk_mib=1.0,
                work_dir=work_dir,
                quiet=True,
            )
            self.assertEqual(res["mode"], "file")
            self.assertEqual(res["allocated_bytes"], 2 * dummy_load.MIB)
            self.assertEqual(list(work_dir.iterdir()), [])

    def test_invalid_arguments_raise(self) -> None:
        with self.assertRaises(ValueError):
            dummy_load.run_load(mode="invalid", rate_mib_per_sec=10.0, cap_mib=1.0, quiet=True)
        with self.assertRaises(ValueError):
            dummy_load.run_load(mode="anon", rate_mib_per_sec=0.0, cap_mib=1.0, quiet=True)
        with self.assertRaises(ValueError):
            dummy_load.run_load(mode="anon", rate_mib_per_sec=10.0, cap_mib=-1.0, quiet=True)

    def test_many_small_chunks_do_not_exhaust_fds(self) -> None:
        """shmem/file modes close each fd right after mmap so >1024 chunks never exhaust fds."""
        num_chunks = 1200
        chunk_mib = dummy_load.PAGE_SIZE / dummy_load.MIB
        cap_mib = chunk_mib * num_chunks

        real_open = os.open
        real_close = os.close

        for mode in ("shmem", "file"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    work_dir = Path(tmp)
                    active_fds: set[int] = set()
                    peak_fds = 0
                    proc_fd_dir = Path("/proc/self/fd")
                    fds_before = len(list(proc_fd_dir.iterdir())) if proc_fd_dir.is_dir() else None

                    def tracked_open(*args: object, **kwargs: object) -> int:
                        nonlocal peak_fds
                        fd = real_open(*args, **kwargs)  # type: ignore[arg-type]
                        active_fds.add(fd)
                        if len(active_fds) > peak_fds:
                            peak_fds = len(active_fds)
                        return fd

                    def tracked_close(fd: int) -> None:
                        active_fds.discard(fd)
                        real_close(fd)

                    with (
                        mock.patch("dummy_load.os.open", side_effect=tracked_open),
                        mock.patch("dummy_load.os.close", side_effect=tracked_close),
                    ):
                        res = dummy_load.run_load(
                            mode=mode,
                            rate_mib_per_sec=10000.0,
                            cap_mib=cap_mib,
                            chunk_mib=chunk_mib,
                            work_dir=work_dir,
                            quiet=True,
                        )

                    self.assertEqual(res["allocated_bytes"], num_chunks * dummy_load.PAGE_SIZE)
                    self.assertEqual(res["pages_touched"], num_chunks)
                    self.assertFalse(res["stopped_early"])
                    self.assertLessEqual(peak_fds, 1, f"Expected <=1 concurrent open fd, got {peak_fds}")
                    self.assertEqual(active_fds, set(), "All opened fds must be closed")
                    if fds_before is not None:
                        fds_after = len(list(proc_fd_dir.iterdir()))
                        self.assertEqual(fds_after, fds_before, "No file descriptors may leak")
                    self.assertEqual(list(work_dir.iterdir()), [], "Backing files must be cleaned up")


if __name__ == "__main__":
    unittest.main()
