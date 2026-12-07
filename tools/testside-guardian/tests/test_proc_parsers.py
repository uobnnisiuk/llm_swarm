"""Unit tests for /proc parsers and configuration validation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import guardian


class TestProcParsers(unittest.TestCase):
    def test_parse_meminfo_normal(self) -> None:
        text = (
            "MemTotal:       131072000 kB\n"
            "MemFree:        50000000 kB\n"
            "MemAvailable:   60000000 kB\n"
            "SwapTotal:      8388608 kB\n"
            "SwapFree:       8384512 kB\n"
        )
        mem_avail, swap_used = guardian.parse_meminfo(text)
        self.assertEqual(mem_avail, 60_000_000 * 1024)
        self.assertEqual(swap_used, (8_388_608 - 8_384_512) * 1024)

    def test_parse_meminfo_zero_swap(self) -> None:
        text = (
            "MemAvailable:   40000000 kB\n"
            "SwapTotal:      0 kB\n"
            "SwapFree:       0 kB\n"
        )
        mem_avail, swap_used = guardian.parse_meminfo(text)
        self.assertEqual(mem_avail, 40_000_000 * 1024)
        self.assertEqual(swap_used, 0)

    def test_parse_meminfo_swap_free_exceeds_total_clamps_to_zero(self) -> None:
        text = (
            "MemAvailable:   40000000 kB\n"
            "SwapTotal:      100 kB\n"
            "SwapFree:       200 kB\n"
        )
        _, swap_used = guardian.parse_meminfo(text)
        self.assertEqual(swap_used, 0)

    def test_parse_meminfo_missing_field_raises(self) -> None:
        text = "MemAvailable: 40000000 kB\nSwapTotal: 1000 kB\n"
        with self.assertRaises(ValueError):
            guardian.parse_meminfo(text)

    def test_parse_meminfo_malformed_raises(self) -> None:
        text = "MemAvailable: notanint kB\nSwapTotal: 1000 kB\nSwapFree: 1000 kB\n"
        with self.assertRaises(ValueError):
            guardian.parse_meminfo(text)

    def test_parse_vmstat_normal(self) -> None:
        text = "pgpgin 12345\npgpgout 67890\npswpin 10\npswpout 4242\n"
        self.assertEqual(guardian.parse_vmstat(text), 4242)

    def test_parse_vmstat_missing_pswpout_raises(self) -> None:
        with self.assertRaises(ValueError):
            guardian.parse_vmstat("pgpgin 100\npswpin 0\n")

    def test_parse_vmstat_negative_raises(self) -> None:
        with self.assertRaises(ValueError):
            guardian.parse_vmstat("pswpout -5\n")

    def test_parse_proc_cgroup_v2_normal_and_hybrid(self) -> None:
        text = (
            "12:pids:/user.slice\n"
            "0::/user.slice/user-1000.slice/user@1000.service/swarm-test.slice/job.scope\n"
        )
        self.assertEqual(
            guardian.parse_proc_cgroup_v2(text),
            "/user.slice/user-1000.slice/user@1000.service/swarm-test.slice/job.scope",
        )

    def test_parse_proc_cgroup_v2_missing_raises(self) -> None:
        with self.assertRaises(ValueError):
            guardian.parse_proc_cgroup_v2("1:name=systemd:/user.slice\n")

    def test_read_sample_from_mock_proc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_dir = Path(tmp)
            (proc_dir / "meminfo").write_text(
                "MemAvailable: 31457280 kB\nSwapTotal: 4194304 kB\nSwapFree: 4193280 kB\n",
                encoding="utf-8",
            )
            (proc_dir / "vmstat").write_text("pswpout 777\n", encoding="utf-8")
            sample = guardian.read_sample(proc_root=tmp, now_mono=10.5, now_wall=1700000000.0)
            self.assertEqual(sample.mem_available_bytes, 30 * guardian.GIB)
            self.assertEqual(sample.swap_used_bytes, 1 * guardian.MIB)
            self.assertEqual(sample.pswpout_pages, 777)
            self.assertEqual(sample.mono_ts, 10.5)

    def test_parse_memory_stat(self) -> None:
        text = (
            "anon 1073741824\n"
            "file 4294967296\n"
            "kernel_stack 131072\n"
            "shmem 268435456\n"
            "malformed_line\n"
            "bad_val notanint\n"
        )
        parsed = guardian.parse_memory_stat(text)
        self.assertEqual(parsed["anon"], 1073741824)
        self.assertEqual(parsed["file"], 4294967296)
        self.assertEqual(parsed["shmem"], 268435456)
        self.assertNotIn("bad_val", parsed)


class TestConfigAndSizes(unittest.TestCase):
    def test_parse_size_bytes(self) -> None:
        self.assertEqual(guardian.parse_size_bytes("2M"), 2 * guardian.MIB)
        self.assertEqual(guardian.parse_size_bytes("17GiB"), 17 * guardian.GIB)
        self.assertEqual(guardian.parse_size_bytes("512K"), 512 * guardian.KIB)
        self.assertEqual(guardian.parse_size_bytes(4096), 4096)

    def test_config_rejects_interval_above_100ms(self) -> None:
        with self.assertRaises(ValueError):
            guardian.GuardianConfig(sample_interval_ms=101)

    def test_config_rejects_invalid_slice_name(self) -> None:
        with self.assertRaises(ValueError):
            guardian.GuardianConfig(slice_name="../root.slice")
        with self.assertRaises(ValueError):
            guardian.GuardianConfig(slice_name="not-a-slice")

    def test_config_from_file_overrides_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "sample_interval_ms": 25,
                        "swap_delta_limit_bytes": "4M",
                        "pswpout_limit_pages": 256,
                        "mem_available_min_bytes": "24G",
                        "predict_floor_bytes": "18G",
                        "cgroup_anon_ratio_limit": 0.80,
                    }
                ),
                encoding="utf-8",
            )
            cfg = guardian.GuardianConfig.from_file(cfg_path)
            self.assertEqual(cfg.sample_interval_ms, 25)
            self.assertEqual(cfg.swap_delta_limit_bytes, 4 * guardian.MIB)
            self.assertEqual(cfg.pswpout_limit_pages, 256)
            self.assertEqual(cfg.mem_available_min_bytes, 24 * guardian.GIB)
            self.assertEqual(cfg.predict_floor_bytes, 18 * guardian.GIB)
            self.assertAlmostEqual(cfg.cgroup_anon_ratio_limit, 0.80)

    def test_config_rejects_invalid_cgroup_anon_ratio_limit(self) -> None:
        with self.assertRaises(ValueError):
            guardian.GuardianConfig(cgroup_anon_ratio_limit=0.0)
        with self.assertRaises(ValueError):
            guardian.GuardianConfig(cgroup_anon_ratio_limit=1.05)
        with self.assertRaises(ValueError):
            guardian.GuardianConfig(cgroup_anon_ratio_limit=-0.1)


if __name__ == "__main__":
    unittest.main()
