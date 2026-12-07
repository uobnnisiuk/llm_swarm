"""Unit tests for H1-H5 hardening features and 2026-12-07 incident regressions."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import guardian
from guardian import GIB, MIB, GuardianConfig, GuardianDaemon, Sample, TriggerEvaluator, Undertaker
import measure_release_latency as h3
from test_cgroup_and_launch import MockEnvMixin


class TestH1H4MemoryHigh(unittest.TestCase, MockEnvMixin):
    def test_compute_memory_high_bytes_alignment_and_bounds(self) -> None:
        self.assertIsNone(guardian.compute_memory_high_bytes(8 * GIB, None))
        high = guardian.compute_memory_high_bytes(8 * GIB, 0.75)
        self.assertEqual(high, 6 * GIB)
        assert high is not None
        self.assertEqual(high % 4096, 0)

        for bad in (0.0, -0.1, 1.0, 1.2, True):
            with self.assertRaises(ValueError):
                guardian.compute_memory_high_bytes(8 * GIB, bad)  # type: ignore[arg-type]

    def test_config_validates_memory_high_ratio_and_h2_params(self) -> None:
        cfg_default = GuardianConfig()
        self.assertEqual(cfg_default.scope_memory_high_ratio, 0.75)
        self.assertEqual(cfg_default.daemon_max_loop_gap_sec, 1.0)
        self.assertEqual(cfg_default.undertaker_heartbeat_timeout_sec, 1.5)

        cfg_disabled = GuardianConfig(scope_memory_high_ratio=None)
        self.assertIsNone(cfg_disabled.scope_memory_high_ratio)

        with self.assertRaises(ValueError):
            GuardianConfig(scope_memory_high_ratio=1.0)
        with self.assertRaises(ValueError):
            GuardianConfig(daemon_max_loop_gap_sec=0.0)
        with self.assertRaises(ValueError):
            GuardianConfig(undertaker_heartbeat_timeout_sec=-1.0)

    def test_verify_scope_cgroup_enforces_expected_memory_high(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp))
            slice_rel = str(env["slice_rel"])
            self.write_proc_cgroup(env["proc_root"], "self", f"{slice_rel}/swarm-test-job1.scope")

            expected_high = 6 * GIB
            # Missing / 'max' memory.high -> fail-closed
            (env["scope_dir"] / "memory.high").write_text("max\n", encoding="utf-8")
            ok, msg, _ = guardian.verify_scope_cgroup(
                env["cg_root"],
                env["proc_root"],
                "swarm-test.slice",
                slice_rel_path=slice_rel,
                expected_memory_max=8 * GIB,
                expected_memory_high=expected_high,
            )
            self.assertFalse(ok)
            self.assertIn("memory.high", msg)

            # Exceeds expected -> fail-closed
            (env["scope_dir"] / "memory.high").write_text(f"{7 * GIB}\n", encoding="utf-8")
            ok2, msg2, _ = guardian.verify_scope_cgroup(
                env["cg_root"],
                env["proc_root"],
                "swarm-test.slice",
                slice_rel_path=slice_rel,
                expected_memory_max=8 * GIB,
                expected_memory_high=expected_high,
            )
            self.assertFalse(ok2)
            self.assertIn("exceeds expected", msg2)

            # Exact expected -> pass
            (env["scope_dir"] / "memory.high").write_text(f"{expected_high}\n", encoding="utf-8")
            ok3, _, info = guardian.verify_scope_cgroup(
                env["cg_root"],
                env["proc_root"],
                "swarm-test.slice",
                slice_rel_path=slice_rel,
                expected_memory_max=8 * GIB,
                expected_memory_high=expected_high,
            )
            self.assertTrue(ok3)
            self.assertEqual(info["memory_high"], str(expected_high))

    def test_memory_events_high_is_recorded_in_telemetry_without_false_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {2 * GIB}\nshmem 0\nfile {4 * GIB}\n", encoding="utf-8"
            )
            (env["scope_dir"] / "memory.events").write_text(
                "low 0\nhigh 42\nmax 0\noom 0\noom_kill 0\n", encoding="utf-8"
            )
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                telemetry_interval_ms=50,
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec = daemon.step(
                Sample(
                    mono_ts=1.0,
                    wall_ts=1_700_000_001.0,
                    mem_available_bytes=40 * GIB,
                    swap_used_bytes=0,
                    pswpout_pages=0,
                )
            )
            self.assertFalse(dec.triggered)
            self.assertEqual(dec.metrics["max_cgroup_high_events"], 42)
            self.assertEqual(dec.metrics["max_cgroup_oom_kill_events"], 0)
            lines = cfg.telemetry_path.read_text(encoding="utf-8").strip().splitlines()
            entry = json.loads(lines[-1])
            self.assertEqual(entry["max_cgroup_high_events"], 42)


class TestH2SelfStallAndUndertaker(unittest.TestCase, MockEnvMixin):
    def test_daemon_self_stall_detection_fires_and_kills_on_large_loop_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                daemon_max_loop_gap_sec=1.0,
                residual_scan_dirs=[tmp],
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec1 = daemon.step(
                Sample(1.0, 1_700_000_001.0, 40 * GIB, 0, 0)
            )
            self.assertFalse(dec1.triggered)

            # Simulate 1.25s stall (e.g. SIGSTOP -> SIGCONT or severe scheduling freeze)
            dec2 = daemon.step(
                Sample(2.25, 1_700_000_002.25, 40 * GIB, 0, 0)
            )
            self.assertTrue(dec2.newly_triggered)
            self.assertTrue(dec2.latched)
            self.assertTrue(any("daemon_loop_stall_detected" in r for r in dec2.reasons))
            self.assertEqual(
                (env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8").strip(), "1"
            )

    def test_undertaker_no_false_trigger_on_healthy_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            (env["scope_dir"] / "cgroup.procs").write_text("4242\n", encoding="utf-8")
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                undertaker_heartbeat_timeout_sec=1.5,
                residual_scan_dirs=[tmp],
            )
            now = 1_700_000_100.0
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 9001,
                    "timestamp_wall": now - 0.1,
                    "latched": False,
                    "slice_rel_path": str(env["slice_rel"]),
                },
            )
            ut = Undertaker(cfg, slice_rel_path=str(env["slice_rel"]), pid_alive_fn=lambda _: True)
            res = ut.check_once(now_wall=now)
            self.assertEqual(res["action"], "ok")
            self.assertFalse(ut.latched)
            self.assertEqual((env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8"), "")

    def test_undertaker_kills_on_stale_heartbeat_sigstop_simulation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            (env["scope_dir"] / "cgroup.procs").write_text("4242\n", encoding="utf-8")
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                undertaker_heartbeat_timeout_sec=1.5,
                residual_scan_dirs=[tmp],
            )
            now = 1_700_000_100.0
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 9001,
                    "timestamp_wall": now - 1.6,
                    "latched": False,
                    "slice_rel_path": str(env["slice_rel"]),
                },
            )
            # Daemon PID is alive (SIGSTOP), but heartbeat is stale >= 1.5s
            ut = Undertaker(cfg, slice_rel_path=str(env["slice_rel"]), pid_alive_fn=lambda _: True)
            res = ut.check_once(now_wall=now)
            self.assertEqual(res["action"], "killed")
            self.assertTrue(ut.latched)
            self.assertTrue(any("undertaker_heartbeat_stale" in r for r in res["reasons"]))
            self.assertEqual(
                (env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8").strip(), "1"
            )
            self.assertTrue(cfg.undertaker_latch_path.is_file())

    def test_undertaker_kills_immediately_on_dead_daemon_sigkill_simulation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            (env["scope_dir"] / "cgroup.procs").write_text("4242\n", encoding="utf-8")
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                undertaker_heartbeat_timeout_sec=1.5,
                residual_scan_dirs=[tmp],
            )
            now = 1_700_000_100.0
            # Heartbeat is only 0.2s old, but daemon PID is dead (SIGKILL)
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 9001,
                    "timestamp_wall": now - 0.2,
                    "latched": False,
                    "slice_rel_path": str(env["slice_rel"]),
                },
            )
            ut = Undertaker(cfg, slice_rel_path=str(env["slice_rel"]), pid_alive_fn=lambda _: False)
            res = ut.check_once(now_wall=now)
            self.assertEqual(res["action"], "killed")
            self.assertTrue(any("undertaker_daemon_dead" in r for r in res["reasons"]))
            self.assertEqual(
                (env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8").strip(), "1"
            )

    def test_undertaker_does_not_false_trigger_when_slice_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                undertaker_heartbeat_timeout_sec=1.5,
                residual_scan_dirs=[tmp],
            )
            now = 1_700_000_100.0
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 9001,
                    "timestamp_wall": now - 5.0,
                    "latched": False,
                    "slice_rel_path": str(env["slice_rel"]),
                },
            )
            ut = Undertaker(cfg, slice_rel_path=str(env["slice_rel"]), pid_alive_fn=lambda _: False)
            res = ut.check_once(now_wall=now)
            self.assertEqual(res["action"], "idle_unhealthy")
            self.assertFalse(ut.latched)
            self.assertEqual((env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8"), "")

    def test_undertaker_flock_prevents_double_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp))
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            ut1 = Undertaker(cfg, slice_rel_path=str(env["slice_rel"]))
            ut2 = Undertaker(cfg, slice_rel_path=str(env["slice_rel"]))
            ut1.acquire_lock()
            try:
                with self.assertRaises(RuntimeError):
                    ut2.acquire_lock()
            finally:
                ut1.release_lock()
            # After release, second instance can acquire lock cleanly
            ut2.acquire_lock()
            ut2.release_lock()

    def test_preflight_rejects_launch_when_undertaker_latched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp))
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            now = 1_700_000_200.0
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 12345,
                    "started_at_wall": now - 10.0,
                    "timestamp_wall": now - 0.1,
                    "latched": False,
                    "slice_rel_path": str(env["slice_rel"]),
                },
            )
            guardian.atomic_write_json(
                cfg.undertaker_latch_path,
                {
                    "latched": True,
                    "ts_epoch": now - 5.0,
                    "reasons": ["undertaker_heartbeat_stale"],
                },
            )
            ok, msg, _ = guardian.fail_closed_preflight(cfg, now_wall=now, pid_alive_fn=lambda _: True)
            self.assertFalse(ok)
            self.assertIn("undertaker is LATCHED", msg)

            # Once daemon is freshly restarted after latch_ts, preflight passes
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 12346,
                    "started_at_wall": now - 1.0,
                    "timestamp_wall": now - 0.1,
                    "latched": False,
                    "slice_rel_path": str(env["slice_rel"]),
                },
            )
            ok2, _, _ = guardian.fail_closed_preflight(cfg, now_wall=now, pid_alive_fn=lambda _: True)
            self.assertTrue(ok2)


class TestResidualBackingFileDetection(unittest.TestCase, MockEnvMixin):
    def test_detect_residual_backing_files_finds_dummy_files_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self.create_mock_env(tmp_path, with_cgroup_kill=True)
            scan_dir = tmp_path / "scan"
            scan_dir.mkdir()
            f_shmem = scan_dir / "dummy_load_shmem_55555.bin"
            f_file = scan_dir / "dummy_load_file_55556.bin"
            f_other = scan_dir / "unrelated_user_data.bin"
            f_shmem.write_bytes(b"\x00" * 8192)
            f_file.write_bytes(b"\x01" * 4096)
            f_other.write_bytes(b"keep-me")

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                residual_scan_dirs=[str(scan_dir)],
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            daemon.step(Sample(1.0, 1_700_000_001.0, 40 * GIB, 0, 0))
            dec = daemon.step(Sample(1.05, 1_700_000_001.05, 40 * GIB, 3 * MIB, 0))
            self.assertTrue(dec.newly_triggered)

            abort_data = json.loads(cfg.latest_abort_path.read_text(encoding="utf-8"))
            residuals = abort_data["residual_backing_files"]
            self.assertEqual(len(residuals), 2)
            names = {Path(r["path"]).name for r in residuals}
            self.assertEqual(names, {"dummy_load_shmem_55555.bin", "dummy_load_file_55556.bin"})
            # Safety invariant: nothing was auto-deleted
            self.assertTrue(f_shmem.is_file())
            self.assertTrue(f_file.is_file())
            self.assertTrue(f_other.is_file())


class TestH3ReleaseLatencyHarness(unittest.TestCase):
    def test_compute_release_latencies_exact_milestones(self) -> None:
        t0 = 1000.0
        samples = [
            h3.ReleaseSample(t0 + 0.010, active_pids=2, slice_mem_current_bytes=2 * GIB, host_mem_available_bytes=8 * GIB),
            h3.ReleaseSample(t0 + 0.025, active_pids=0, slice_mem_current_bytes=512 * MIB, host_mem_available_bytes=9 * GIB),
            h3.ReleaseSample(t0 + 0.040, active_pids=0, slice_mem_current_bytes=4 * MIB, host_mem_available_bytes=11 * GIB),
            h3.ReleaseSample(t0 + 0.055, active_pids=0, slice_mem_current_bytes=0, host_mem_available_bytes=11_900 * MIB),
        ]
        lat = h3.compute_release_latencies(
            t0_wall=t0,
            samples=samples,
            mem_avail_baseline_bytes=12 * GIB,
            mem_avail_min_bytes=8 * GIB,
            mem_current_zero_threshold_bytes=16 * MIB,
            recovery_fraction=0.90,
        )
        self.assertAlmostEqual(lat["procs_zero_ms"], 25.0, places=1)
        self.assertAlmostEqual(lat["mem_current_zero_ms"], 40.0, places=1)
        self.assertAlmostEqual(lat["mem_available_recovered_ms"], 55.0, places=1)

    def test_summarize_trials_min_median_max(self) -> None:
        trials = [
            {"status": "ok", "latencies": {"procs_zero_ms": 10.0, "mem_current_zero_ms": 20.0, "mem_available_recovered_ms": 30.0}},
            {"status": "ok", "latencies": {"procs_zero_ms": 30.0, "mem_current_zero_ms": 50.0, "mem_available_recovered_ms": 60.0}},
            {"status": "ok", "latencies": {"procs_zero_ms": 20.0, "mem_current_zero_ms": 40.0, "mem_available_recovered_ms": 45.0}},
            {"status": "skipped_insufficient_host_ram"},
        ]
        summary = h3.summarize_trials(trials)
        self.assertEqual(summary["completed_trials"], 3)
        self.assertEqual(summary["procs_zero_ms"], {"min": 10.0, "median": 20.0, "max": 30.0, "n": 3})
        self.assertEqual(summary["mem_available_recovered_ms"]["max"], 60.0)


class TestH5IncidentRegressions(unittest.TestCase, MockEnvMixin):
    def test_incident_s1_high_mem_available_swap_creep_triggers_a_at_2mib(self) -> None:
        """H5-S1: MemAvailable stays high (56 GiB) while swap creeps up -> Trigger (a) fires at +2 MiB."""
        ev = TriggerEvaluator(GuardianConfig())
        fired_at_delta_mib = None
        for i in range(40):
            t = i * 0.05
            swap_mib = 12.0 + 0.1 * i
            dec = ev.evaluate(
                Sample(
                    mono_ts=t,
                    wall_ts=1_700_000_000.0 + t,
                    mem_available_bytes=56 * GIB,
                    swap_used_bytes=int(swap_mib * MIB),
                    pswpout_pages=0,
                )
            )
            if dec.newly_triggered:
                fired_at_delta_mib = dec.metrics["swap_delta_bytes"] / MIB
                self.assertTrue(any("swap_delta_exceeded" in r for r in dec.reasons))
                break
        self.assertIsNotNone(fired_at_delta_mib)
        assert fired_at_delta_mib is not None
        self.assertAlmostEqual(fired_at_delta_mib, 2.0, places=2)

    def test_incident_s2_trigger_e_anon_plus_shmem_and_unbounded_exclusion(self) -> None:
        """H5-S2: Trigger (e) accounts for anon+shmem combined and skips memory.max=max."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            unbounded = env["slice_dir"] / "unbounded.scope"
            unbounded.mkdir()
            (unbounded / "memory.max").write_text("max\n", encoding="utf-8")
            (unbounded / "memory.stat").write_text(f"anon {99 * GIB}\nshmem {99 * GIB}\n", encoding="utf-8")

            # Scope with 8 GiB max: 3.4 GiB anon + 3.4 GiB shmem = 6.8 GiB (85.0%)
            scope_max = 8 * GIB
            half_85 = (int(scope_max * 0.85) // 2) + 1
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {half_85}\nshmem {half_85}\nfile {half_85 + 1 * GIB}\n", encoding="utf-8"
            )
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                residual_scan_dirs=[tmp],
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec = daemon.step(Sample(1.0, 1_700_000_001.0, 40 * GIB, 0, 0))
            self.assertTrue(dec.newly_triggered)
            self.assertTrue(any("cgroup_anon_near_limit" in r for r in dec.reasons))
            self.assertFalse(any("unbounded.scope" in r for r in dec.reasons))

    def test_incident_s3_other_process_swap_triggers_a_and_b_despite_flat_scope(self) -> None:
        """H5-S3: Test scope anon/shmem is flat, while host SwapUsed & pswpout rise (other processes)."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            # Test scope usage stays completely flat & low (512 MiB / 8 GiB = 6.25%)
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {256 * MIB}\nshmem {256 * MIB}\nfile {512 * MIB}\n", encoding="utf-8"
            )
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                residual_scan_dirs=[tmp],
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec0 = daemon.step(Sample(0.0, 1_700_000_000.0, 35 * GIB, 0, 1000))
            self.assertFalse(dec0.triggered)

            # Other processes get swapped out: +2.5 MiB swap & +640 pswpout pages in 50ms
            dec1 = daemon.step(Sample(0.05, 1_700_000_000.05, 34 * GIB, int(2.5 * MIB), 1640))
            self.assertTrue(dec1.newly_triggered)
            self.assertTrue(any("swap_delta_exceeded" in r for r in dec1.reasons))
            self.assertTrue(any("pswpout_rate_exceeded" in r for r in dec1.reasons))
            self.assertFalse(any("cgroup_anon_near_limit" in r for r in dec1.reasons))
            self.assertEqual(
                (env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8").strip(), "1"
            )


if __name__ == "__main__":
    unittest.main()
