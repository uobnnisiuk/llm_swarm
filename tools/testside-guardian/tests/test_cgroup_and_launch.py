"""Unit tests for cgroup safety verification, slice killing, daemon abort, and fail-closed launch."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import tempfile
import time
import unittest

import guardian
from guardian import GIB, MIB, GuardianConfig, GuardianDaemon, Sample


class MockEnvMixin:
    """Helper to build mock cgroupfs and procfs trees inside a TemporaryDirectory."""

    def create_mock_env(self, root: Path, *, with_cgroup_kill: bool = True) -> dict[str, Path]:
        cg_root = root / "cgroup"
        proc_root = root / "proc"
        state_dir = root / "state"
        slice_rel = "/user.slice/user-1000.slice/user@1000.service/swarm-test.slice"
        slice_dir = cg_root / slice_rel.lstrip("/")
        scope_dir = slice_dir / "swarm-test-job1.scope"
        scope_dir.mkdir(parents=True)
        proc_root.mkdir(parents=True)
        state_dir.mkdir(parents=True)

        (slice_dir / "memory.swap.max").write_text("0\n", encoding="utf-8")
        (slice_dir / "memory.max").write_text(f"{32 * GIB}\n", encoding="utf-8")
        (slice_dir / "memory.current").write_text(f"{512 * MIB}\n", encoding="utf-8")
        if with_cgroup_kill:
            (slice_dir / "cgroup.kill").write_text("", encoding="utf-8")

        (scope_dir / "memory.swap.max").write_text("0\n", encoding="utf-8")
        (scope_dir / "memory.max").write_text(f"{8 * GIB}\n", encoding="utf-8")
        (scope_dir / "cgroup.procs").write_text("", encoding="utf-8")

        # Default /proc/self/cgroup outside test slice (e.g. guardian daemon)
        self.write_proc_cgroup(
            proc_root, "self", "/user.slice/user-1000.slice/user@1000.service/app.slice/guardian.service"
        )
        return {
            "cg_root": cg_root,
            "proc_root": proc_root,
            "state_dir": state_dir,
            "slice_dir": slice_dir,
            "scope_dir": scope_dir,
            "slice_rel": Path(slice_rel),
        }

    def write_proc_cgroup(self, proc_root: Path, pid: int | str, cg_path: str) -> None:
        p = proc_root / str(pid)
        p.mkdir(parents=True, exist_ok=True)
        (p / "cgroup").write_text(f"0::{cg_path}\n", encoding="utf-8")


class TestCgroupSafetyAndKill(unittest.TestCase, MockEnvMixin):
    def test_kill_uses_cgroup_kill_when_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            report = guardian.kill_test_slice(
                cgroup_root=env["cg_root"],
                slice_rel_path=str(env["slice_rel"]),
                slice_name="swarm-test.slice",
                proc_root=env["proc_root"],
            )
            self.assertTrue(report.success)
            self.assertEqual(report.method, "cgroup.kill")
            self.assertEqual((env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8").strip(), "1")

    def test_kill_fallback_only_kills_verified_test_slice_pids(self) -> None:
        """Critical invariant: production/outside-slice PIDs are NEVER sent SIGKILL."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=False)
            slice_rel = str(env["slice_rel"])

            # Put 5 PIDs in cgroup.procs:
            # 1001, 1002: genuinely inside swarm-test.slice
            # 2001: production inference in app.slice (MUST NOT BE KILLED)
            # 1: init (MUST NOT BE KILLED)
            # 9999: guardian self PID (MUST NOT BE KILLED)
            (env["scope_dir"] / "cgroup.procs").write_text(
                "1001\n1002\n2001\n1\n9999\n", encoding="utf-8"
            )
            self.write_proc_cgroup(env["proc_root"], 1001, f"{slice_rel}/swarm-test-job1.scope")
            self.write_proc_cgroup(env["proc_root"], 1002, f"{slice_rel}/swarm-test-job1.scope")
            self.write_proc_cgroup(
                env["proc_root"],
                2001,
                "/user.slice/user-1000.slice/user@1000.service/app.slice/qwen4-prod.service",
            )
            self.write_proc_cgroup(env["proc_root"], 1, "/init.scope")
            self.write_proc_cgroup(env["proc_root"], 9999, f"{slice_rel}/oops.scope")

            killed_calls: list[tuple[int, int]] = []

            def fake_kill(pid: int, sig: int) -> None:
                killed_calls.append((pid, sig))
                # Simulate process disappearing from cgroup.procs after SIGKILL
                procs_file = env["scope_dir"] / "cgroup.procs"
                remaining = [
                    line for line in procs_file.read_text(encoding="utf-8").splitlines()
                    if line.strip() != str(pid)
                ]
                procs_file.write_text("\n".join(remaining) + "\n", encoding="utf-8")

            report = guardian.kill_test_slice(
                cgroup_root=env["cg_root"],
                slice_rel_path=slice_rel,
                slice_name="swarm-test.slice",
                proc_root=env["proc_root"],
                kill_fn=fake_kill,
                self_pid=9999,
            )

            self.assertTrue(report.success)
            self.assertEqual(report.method, "cgroup.procs")
            self.assertEqual(killed_calls, [(1001, signal.SIGKILL), (1002, signal.SIGKILL)])
            skipped_pids = {entry["pid"]: entry["reason"] for entry in report.skipped_pids}
            self.assertEqual(skipped_pids[2001], "outside_test_slice")
            self.assertEqual(skipped_pids[1], "protected_pid")
            self.assertEqual(skipped_pids[9999], "protected_pid")

    def test_kill_refuses_wrong_slice_or_traversal_or_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            # Wrong slice name
            rep1 = guardian.kill_test_slice(
                cgroup_root=env["cg_root"],
                slice_rel_path="/user.slice/user-1000.slice/user@1000.service/app.slice",
                slice_name="swarm-test.slice",
                proc_root=env["proc_root"],
            )
            self.assertFalse(rep1.success)
            self.assertEqual(rep1.method, "refused")

            # Path traversal
            rep2 = guardian.kill_test_slice(
                cgroup_root=env["cg_root"],
                slice_rel_path="/user.slice/../swarm-test.slice",
                slice_name="swarm-test.slice",
                proc_root=env["proc_root"],
            )
            self.assertFalse(rep2.success)
            self.assertEqual(rep2.method, "refused")

            # Symlinked slice directory
            evil_target = Path(tmp) / "outside"
            evil_target.mkdir()
            sym_slice = env["cg_root"] / "evil" / "swarm-test.slice"
            sym_slice.parent.mkdir(parents=True)
            sym_slice.symlink_to(evil_target)
            rep3 = guardian.kill_test_slice(
                cgroup_root=env["cg_root"],
                slice_rel_path="/evil/swarm-test.slice",
                slice_name="swarm-test.slice",
                proc_root=env["proc_root"],
            )
            self.assertFalse(rep3.success)
            self.assertEqual(rep3.method, "refused")


class TestDaemonAndFailClosedLaunch(unittest.TestCase, MockEnvMixin):
    def test_daemon_writes_telemetry_abort_json_and_latches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                telemetry_interval_ms=50,
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))

            # Step 1: baseline (safe)
            dec1 = daemon.step(
                Sample(
                    mono_ts=1.0,
                    wall_ts=1_700_000_001.0,
                    mem_available_bytes=40 * GIB,
                    swap_used_bytes=0,
                    pswpout_pages=100,
                )
            )
            self.assertFalse(dec1.triggered)
            self.assertTrue(cfg.heartbeat_path.is_file())
            self.assertTrue(cfg.telemetry_path.is_file())
            self.assertFalse(cfg.latest_abort_path.is_file())

            # Step 2: swap burst +3 MiB -> triggers, kills slice, writes abort JSON, latches
            dec2 = daemon.step(
                Sample(
                    mono_ts=1.05,
                    wall_ts=1_700_000_001.05,
                    mem_available_bytes=40 * GIB,
                    swap_used_bytes=3 * MIB,
                    pswpout_pages=100,
                )
            )
            self.assertTrue(dec2.newly_triggered)
            self.assertTrue(dec2.latched)
            self.assertTrue(cfg.latest_abort_path.is_file())

            abort_data = json.loads(cfg.latest_abort_path.read_text(encoding="utf-8"))
            self.assertEqual(abort_data["kill_report"]["method"], "cgroup.kill")
            self.assertEqual(abort_data["slice_memory_current_bytes"], 512 * MIB)
            self.assertTrue(any("swap_delta_exceeded" in r for r in abort_data["reasons"]))

            # Heartbeat reflects latched=True, so preflight MUST fail closed!
            ok, msg, _ = guardian.fail_closed_preflight(
                cfg, now_wall=1_700_000_001.2, pid_alive_fn=lambda _pid: True
            )
            self.assertFalse(ok)
            self.assertIn("LATCHED", msg)

    def test_daemon_refuses_to_run_inside_test_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp))
            self.write_proc_cgroup(
                env["proc_root"], "self", f"{env['slice_rel']}/guardian.scope"
            )
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            with self.assertRaises(RuntimeError):
                daemon._assert_not_inside_test_slice()

    def test_fail_closed_preflight_checks_heartbeat_freshness_and_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp))
            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            now = 1_700_000_100.0
            # 1. Missing heartbeat -> fail
            ok, _, _ = guardian.fail_closed_preflight(cfg, now_wall=now, pid_alive_fn=lambda _: True)
            self.assertFalse(ok)

            # 2. Fresh heartbeat -> pass
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 12345,
                    "timestamp_wall": now - 0.2,
                    "latched": False,
                    "slice_rel_path": str(env["slice_rel"]),
                },
            )
            ok, _, _ = guardian.fail_closed_preflight(cfg, now_wall=now, pid_alive_fn=lambda _: True)
            self.assertTrue(ok)

            # 3. Stale heartbeat (>= 1.0s) -> fail
            ok, msg, _ = guardian.fail_closed_preflight(
                cfg, now_wall=now + 1.0, pid_alive_fn=lambda _: True
            )
            self.assertFalse(ok)
            self.assertIn("stale", msg)

            # 4. Slice memory.swap.max != 0 -> fail
            (env["slice_dir"] / "memory.swap.max").write_text("max\n", encoding="utf-8")
            ok, msg, _ = guardian.fail_closed_preflight(
                cfg, now_wall=now, pid_alive_fn=lambda _: True
            )
            self.assertFalse(ok)
            self.assertIn("memory.swap.max", msg)

    def test_exec_in_scope_fail_closed_on_nonzero_swap_max(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp))
            slice_rel = str(env["slice_rel"])
            self.write_proc_cgroup(env["proc_root"], "self", f"{slice_rel}/swarm-test-job1.scope")

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            now = time.time()
            guardian.atomic_write_json(
                cfg.heartbeat_path,
                {
                    "pid": 12345,
                    "timestamp_wall": now - 0.1,
                    "latched": False,
                    "slice_rel_path": slice_rel,
                },
            )

            exec_called: list[tuple[str, list[str]]] = []

            def fake_exec(prog: str, argv: list[str]) -> None:
                exec_called.append((prog, argv))

            args = argparse.Namespace(
                slice_rel_path=slice_rel,
                expected_memory_max=8 * GIB,
                command=["--", "/bin/echo", "hello"],
            )

            # Non-zero memory.swap.max -> MUST NOT exec
            (env["scope_dir"] / "memory.swap.max").write_text("max\n", encoding="utf-8")
            rc = guardian.cmd_exec_in_scope(
                args, cfg, exec_fn=fake_exec, now_wall=now, pid_alive_fn=lambda _: True
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(exec_called, [])

            # memory.swap.max == 0 -> MUST exec
            (env["scope_dir"] / "memory.swap.max").write_text("0\n", encoding="utf-8")
            rc2 = guardian.cmd_exec_in_scope(
                args, cfg, exec_fn=fake_exec, now_wall=now, pid_alive_fn=lambda _: True
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(exec_called, [("/bin/echo", ["/bin/echo", "hello"])])


class TestTriggerECgroupAnon(unittest.TestCase, MockEnvMixin):
    """Tests for trigger (e): cgroup memory.stat (anon + shmem) approaching finite memory.max."""

    def _safe_sample(self, t: float) -> Sample:
        return Sample(
            mono_ts=t,
            wall_ts=1_700_000_000.0 + t,
            mem_available_bytes=40 * GIB,
            swap_used_bytes=0,
            pswpout_pages=0,
        )

    def test_trigger_e_fires_at_85_percent_anon_on_scope_and_latches(self) -> None:
        """(i) Synthetic cgroupfs: scope anon reaching 85% of memory.max triggers, kills, and latches."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            scope_max = 8 * GIB
            (env["slice_dir"] / "memory.stat").write_text(
                f"anon {4 * GIB}\nfile {2 * GIB}\n", encoding="utf-8"
            )
            # Just below 85% on scope -> must NOT trigger
            below_85 = int(scope_max * 0.849)
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {below_85}\nfile {1 * GIB}\n", encoding="utf-8"
            )

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                telemetry_interval_ms=50,
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))

            dec1 = daemon.step(self._safe_sample(1.0))
            self.assertFalse(dec1.triggered)
            self.assertFalse(dec1.latched)
            self.assertFalse(cfg.latest_abort_path.is_file())

            # Reach exactly 85% of 8 GiB -> MUST trigger, kill slice, record abort JSON, and latch
            at_85 = int(scope_max * 0.85)
            # Ensure integer division ratio >= 0.85
            if at_85 / scope_max < 0.85:
                at_85 += 1
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {at_85}\nfile {1 * GIB}\n", encoding="utf-8"
            )
            dec2 = daemon.step(self._safe_sample(1.05))
            self.assertTrue(dec2.triggered)
            self.assertTrue(dec2.newly_triggered)
            self.assertTrue(dec2.latched)
            self.assertEqual(
                (env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8").strip(), "1"
            )
            self.assertTrue(cfg.latest_abort_path.is_file())

            abort_data = json.loads(cfg.latest_abort_path.read_text(encoding="utf-8"))
            self.assertEqual(abort_data["kill_report"]["method"], "cgroup.kill")
            self.assertTrue(any("cgroup_anon_near_limit" in r for r in abort_data["reasons"]))
            reason = next(r for r in abort_data["reasons"] if "cgroup_anon_near_limit" in r)
            self.assertIn("swarm-test.slice/swarm-test-job1.scope", reason)
            self.assertIn(str(at_85), reason)
            self.assertIn(str(scope_max), reason)

            # Subsequent step stays latched without re-triggering
            dec3 = daemon.step(self._safe_sample(1.10))
            self.assertTrue(dec3.latched)
            self.assertFalse(dec3.newly_triggered)

    def test_trigger_e_fires_at_85_percent_anon_on_slice_itself(self) -> None:
        """Trigger (e) also monitors the test slice itself (not just child scopes)."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            slice_max = 32 * GIB
            slice_anon_85 = int(slice_max * 0.85)
            if slice_anon_85 / slice_max < 0.85:
                slice_anon_85 += 1
            (env["slice_dir"] / "memory.stat").write_text(
                f"anon {slice_anon_85}\nfile 0\n", encoding="utf-8"
            )
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {1 * GIB}\nfile 0\n", encoding="utf-8"
            )

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec = daemon.step(self._safe_sample(1.0))
            self.assertTrue(dec.newly_triggered)
            self.assertTrue(dec.latched)
            reason = next(r for r in dec.reasons if "cgroup_anon_near_limit" in r)
            self.assertIn("cgroup=swarm-test.slice ", reason)
            self.assertIn(str(slice_anon_85), reason)
            self.assertIn(str(slice_max), reason)

    def test_trigger_e_ignores_large_file_cache_when_anon_is_small(self) -> None:
        """(ii) Reclaimable page cache ('file') near memory.max must NOT trigger when anon is small."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            (env["slice_dir"] / "memory.stat").write_text(
                f"anon {1 * GIB}\nfile {30 * GIB}\n", encoding="utf-8"
            )
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {512 * MIB}\nfile {int(7.8 * GIB)}\n", encoding="utf-8"
            )

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec = daemon.step(self._safe_sample(1.0))
            self.assertFalse(dec.triggered, f"Unexpected trigger on file cache: {dec.reasons}")
            self.assertFalse(dec.latched)
            self.assertEqual((env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8"), "")

    def test_trigger_e_skips_unbounded_memory_max_while_launch_remains_fail_closed(self) -> None:
        """(iii) cgroup with memory.max=max is skipped by trigger (e); launch check still rejects it."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            (env["slice_dir"] / "memory.max").write_text("max\n", encoding="utf-8")
            (env["slice_dir"] / "memory.stat").write_text(
                f"anon {100 * GIB}\nfile {50 * GIB}\n", encoding="utf-8"
            )
            (env["scope_dir"] / "memory.max").write_text("max\n", encoding="utf-8")
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {100 * GIB}\nfile {10 * GIB}\n", encoding="utf-8"
            )

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec = daemon.step(self._safe_sample(1.0))
            self.assertFalse(dec.triggered, f"Unexpected trigger on memory.max=max: {dec.reasons}")
            self.assertIsNone(dec.metrics["max_cgroup_anon_ratio"])

            # Fail-closed startup verification must still reject memory.max=max on scope
            slice_rel = str(env["slice_rel"])
            self.write_proc_cgroup(env["proc_root"], "self", f"{slice_rel}/swarm-test-job1.scope")
            ok_cg, msg_cg, _ = guardian.verify_scope_cgroup(
                cgroup_root=env["cg_root"],
                proc_root=env["proc_root"],
                slice_name="swarm-test.slice",
                slice_rel_path=slice_rel,
            )
            self.assertFalse(ok_cg)
            self.assertIn("memory.max='max'", msg_cg)

    def test_trigger_e_respects_custom_ratio_limit(self) -> None:
        """Custom cgroup_anon_ratio_limit (e.g. 0.70) overrides default 0.85."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            scope_max = 8 * GIB
            anon_75 = int(scope_max * 0.75)
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {anon_75}\nfile 0\n", encoding="utf-8"
            )

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                cgroup_anon_ratio_limit=0.70,
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec = daemon.step(self._safe_sample(1.0))
            self.assertTrue(dec.newly_triggered)
            self.assertTrue(any("cgroup_anon_near_limit" in r for r in dec.reasons))

    def test_trigger_e_fires_at_85_percent_shmem_dominant_and_latches(self) -> None:
        """(iv) shmem-dominant workload (small anon, large shmem) triggers at 85% without double-counting file."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            scope_max = 8 * GIB
            small_anon = 128 * MIB

            (env["slice_dir"] / "memory.stat").write_text(
                f"anon {512 * MIB}\nshmem {1 * GIB}\nfile {2 * GIB}\n", encoding="utf-8"
            )

            # Just below 85% for (anon + shmem), while 'file' includes shmem + extra page cache.
            # If 'file' were wrongly added to 'shmem', ratio would be ~170% and falsely trigger here.
            below_85_total = int(scope_max * 0.849)
            shmem_below = below_85_total - small_anon
            file_below = shmem_below + 512 * MIB
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {small_anon}\nshmem {shmem_below}\nfile {file_below}\n", encoding="utf-8"
            )

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
                telemetry_interval_ms=50,
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))

            dec1 = daemon.step(self._safe_sample(1.0))
            self.assertFalse(dec1.triggered, f"Unexpected trigger below 85%: {dec1.reasons}")
            self.assertFalse(dec1.latched)
            self.assertFalse(cfg.latest_abort_path.is_file())
            target1 = dec1.metrics["max_cgroup_anon_target"]
            self.assertEqual(target1["anon_bytes"], small_anon)
            self.assertEqual(target1["shmem_bytes"], shmem_below)
            self.assertEqual(target1["total_bytes"], small_anon + shmem_below)

            # Reach 85% via (small anon + large shmem) -> MUST trigger, kill slice, record abort JSON, and latch
            at_85_total = int(scope_max * 0.85)
            if at_85_total / scope_max < 0.85:
                at_85_total += 1
            shmem_at = at_85_total - small_anon
            file_at = shmem_at + 512 * MIB
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {small_anon}\nshmem {shmem_at}\nfile {file_at}\n", encoding="utf-8"
            )

            dec2 = daemon.step(self._safe_sample(1.05))
            self.assertTrue(dec2.triggered)
            self.assertTrue(dec2.newly_triggered)
            self.assertTrue(dec2.latched)
            self.assertEqual(
                (env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8").strip(), "1"
            )
            self.assertTrue(cfg.latest_abort_path.is_file())

            abort_data = json.loads(cfg.latest_abort_path.read_text(encoding="utf-8"))
            self.assertEqual(abort_data["kill_report"]["method"], "cgroup.kill")
            reason = next(r for r in abort_data["reasons"] if "cgroup_anon_near_limit" in r)
            self.assertIn("swarm-test.slice/swarm-test-job1.scope", reason)
            self.assertIn(str(small_anon), reason)
            self.assertIn(str(shmem_at), reason)
            self.assertIn(str(at_85_total), reason)
            self.assertIn(str(scope_max), reason)
            self.assertIn("85.0%", reason)

            target2 = abort_data["metrics"]["max_cgroup_anon_target"]
            self.assertEqual(target2["cgroup"], "swarm-test.slice/swarm-test-job1.scope")
            self.assertEqual(target2["anon_bytes"], small_anon)
            self.assertEqual(target2["shmem_bytes"], shmem_at)
            self.assertEqual(target2["total_bytes"], at_85_total)
            self.assertEqual(target2["memory_max_bytes"], scope_max)
            self.assertGreaterEqual(target2["ratio"], 0.85)

    def test_trigger_e_ignores_large_regular_file_cache_with_small_anon_and_shmem(self) -> None:
        """(v) Regular file page cache dominant (large file, small shmem, small anon) must NOT trigger."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self.create_mock_env(Path(tmp), with_cgroup_kill=True)
            (env["slice_dir"] / "memory.stat").write_text(
                f"anon {1 * GIB}\nshmem {512 * MIB}\nfile {30 * GIB}\n", encoding="utf-8"
            )
            scope_anon = 256 * MIB
            scope_shmem = 256 * MIB
            scope_file = int(7.8 * GIB)
            (env["scope_dir"] / "memory.stat").write_text(
                f"anon {scope_anon}\nshmem {scope_shmem}\nfile {scope_file}\n", encoding="utf-8"
            )

            cfg = GuardianConfig(
                state_dir=str(env["state_dir"]),
                cgroup_root=str(env["cg_root"]),
                proc_root=str(env["proc_root"]),
            )
            daemon = GuardianDaemon(cfg, slice_rel_path=str(env["slice_rel"]))
            dec = daemon.step(self._safe_sample(1.0))
            self.assertFalse(
                dec.triggered, f"Unexpected trigger on regular file cache: {dec.reasons}"
            )
            self.assertFalse(dec.latched)
            self.assertEqual((env["slice_dir"] / "cgroup.kill").read_text(encoding="utf-8"), "")
            target = dec.metrics["max_cgroup_anon_target"]
            self.assertEqual(target["cgroup"], "swarm-test.slice/swarm-test-job1.scope")
            self.assertEqual(target["anon_bytes"], scope_anon)
            self.assertEqual(target["shmem_bytes"], scope_shmem)
            self.assertEqual(target["total_bytes"], scope_anon + scope_shmem)
            self.assertEqual(target["file_bytes"], scope_file)
            self.assertLess(target["ratio"], 0.10)


if __name__ == "__main__":
    unittest.main()
