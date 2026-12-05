"""CG-02 tests: E1 host routing & path mapping, E2 cgroup peak & OOM evidence,
E3 timeout stop/rm cleanup guarantee, E4 memory envelope & profile cap enforcement,
and E5 single run-wide wall-clock budget across multiple Gate 1 steps.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from orchestrator.config import load_experiment_freeze, load_node_paths
from orchestrator.db import SwarmDB
from orchestrator.execution_backend import (
    CommandResult,
    ExecutionBackend,
    LocalContainerBackend,
    RemoteSSHContainerBackend,
    _RawExecResult,
    create_execution_backend,
)
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.llm_client import GenerationResponse, MockLLMClient
from orchestrator.main import (
    StartupConfigValidationError,
    cli_main,
    validate_startup_config,
)
from orchestrator.models import (
    AgentVerdict,
    Arm,
    BudgetsConfig,
    ExecutionMode,
    TaskRecord,
)
from orchestrator.scheduler import ExperimentScheduler
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball, materialize_isolated_workspace

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


def _init_minimal_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")
    (path / "tests").mkdir(exist_ok=True)
    (path / "tests" / "BasicTests.cs").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@localhost"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "base"], check=True, capture_output=True)


class _SlowDurationFakeBackend(ExecutionBackend):
    """Fake backend returning controlled per-step durations for E5 run-budget testing."""

    mode_name = ExecutionMode.MODE_A_EVO.value

    def __init__(self, step_durations_sec: list[float]) -> None:
        self._durations = list(step_durations_sec)
        self.calls: list[dict[str, Any]] = []

    def build_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> list[str]:
        return ["fake", command]

    def run_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        memory_limit_gib: float | None = None,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> CommandResult:
        idx = len(self.calls)
        dur = self._durations[idx] if idx < len(self._durations) else 0.1
        self.calls.append({"command": command, "timeout_sec": timeout_sec, "duration_sec": dur})
        return CommandResult(
            exit_code=0,
            stdout="ok\n",
            stderr="",
            duration_sec=dur,
            peak_rss_mib=128.0,
            oom_killed=False,
            command_rendered=command,
            memory_measurement_status="measured_cgroup",
            oom_kill_count=0,
            termination_category="normal",
        )


class TestCG02ExecutionControls(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source_repo = self.base / "source_repo"
        _init_minimal_repo(self.source_repo)
        self.snapshot_tar = build_stripped_tarball(
            self.source_repo, "HEAD", self.base / "snapshots" / "CG02-01.tar"
        )
        self.ws = self.base / "ws"
        materialize_isolated_workspace(self.snapshot_tar, self.ws)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- E1: Execution host selection, transfer -> remote run -> retrieval, path mapping ---

    def test_e1_host_selection_path_mapping_and_transfer_lifecycle(self) -> None:
        control_workdirs = (self.base / "control_workdirs").resolve()
        local_ws = control_workdirs / "run-01" / "slot-1"
        local_ws.mkdir(parents=True, exist_ok=True)

        node_paths = {
            "control_plane": {"host": "k8-plus"},
            "compute_plane_mode_a": {
                "host": "evo-x3",
                "ssh_target": "swarm@evo-x3",
                "container_runtime": "docker",
                "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                "nuget_cache_dir": "/srv/swarm-worker/nuget_cache",
                "workdirs_root": "/srv/swarm-worker/workdirs",
                "path_mappings": [
                    {
                        "control": str(control_workdirs),
                        "remote": "/srv/swarm-worker/workdirs",
                    },
                    {
                        "control": "/opt/swarm-p1/nuget_cache",
                        "remote": "/srv/swarm-worker/nuget_cache",
                    },
                ],
            },
            "compute_plane_mode_b": {
                "host": "k8-plus",
                "ssh_target": "",
                "container_runtime": "docker",
                "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                "nuget_cache_dir": "/opt/swarm-p1/nuget_cache",
                "workdirs_root": str(control_workdirs),
            },
        }
        budgets = BudgetsConfig(container_memory_limit_gib=6.0)

        backend_a = create_execution_backend(ExecutionMode.MODE_A_EVO, node_paths, budgets)
        backend_b = create_execution_backend(
            ExecutionMode.MODE_B_K8_BUILD_SPLIT, node_paths, budgets
        )
        self.assertIsInstance(backend_a, RemoteSSHContainerBackend)
        self.assertEqual(backend_a.execution_host, "evo-x3")
        self.assertEqual(backend_a.ssh_target, "swarm@evo-x3")
        self.assertIsInstance(backend_b, LocalContainerBackend)
        self.assertEqual(backend_b.execution_host, "k8-plus")

        executed_argvs: list[list[str]] = []

        def _fake_exec(
            argv: list[str],
            cwd: Path | None,
            env: dict[str, str] | None,
            timeout_sec: float | None,
        ) -> _RawExecResult:
            executed_argvs.append(list(argv))
            return _RawExecResult(exit_code=0, stdout="ok\n", stderr="", duration_sec=0.2)

        backend_a._exec = _fake_exec
        backend_a._cgroup_reader = lambda _cid: ("268435456\n", "oom_kill 0\n")

        res = backend_a.run_command(
            workdir=local_ws,
            command="dotnet test",
            nuget_cache_dir=Path("/opt/swarm-p1/nuget_cache"),
        )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.execution_host, "evo-x3")
        self.assertEqual(res.peak_rss_mib, 256.0)

        # Verify order: mkdir -> rsync push -> ssh docker run -> ssh docker rm -f -> rsync pull
        self.assertEqual(len(executed_argvs), 5)
        mkdir_cmd, push_cmd, run_cmd, rm_cmd, pull_cmd = executed_argvs

        expected_remote_ws = "/srv/swarm-worker/workdirs/run-01/slot-1"
        self.assertEqual(mkdir_cmd[0], "ssh")
        self.assertIn(expected_remote_ws, mkdir_cmd[-1])

        self.assertEqual(push_cmd[0], "rsync")
        self.assertEqual(push_cmd[-2], f"{local_ws.as_posix()}/")
        self.assertEqual(push_cmd[-1], f"swarm@evo-x3:{expected_remote_ws}/")

        self.assertEqual(run_cmd[0], "ssh")
        self.assertIn("swarm@evo-x3", run_cmd)
        self.assertIn(f"{expected_remote_ws}:/workspace", run_cmd[-1])
        self.assertNotIn(f"{local_ws.as_posix()}:/workspace", run_cmd[-1])
        self.assertIn("/srv/swarm-worker/nuget_cache:/nuget_cache:ro", run_cmd[-1])

        self.assertEqual(rm_cmd[0], "ssh")
        self.assertIn("rm -f", rm_cmd[-1])

        self.assertEqual(pull_cmd[0], "rsync")
        self.assertEqual(pull_cmd[-2], f"swarm@evo-x3:{expected_remote_ws}/")
        self.assertEqual(pull_cmd[-1], f"{local_ws.as_posix()}/")

    # --- E2: cgroup peak measurement, unmeasured fallback, OOM evidence vs bare exit 137 ---

    def test_e2_cgroup_peak_measured_unmeasured_and_oom_evidence(self) -> None:
        def _exec_exit(code: int):
            def _fn(
                argv: list[str],
                cwd: Path | None,
                env: dict[str, str] | None,
                timeout_sec: float | None,
            ) -> _RawExecResult:
                if len(argv) >= 2 and argv[1] in ("rm", "stop"):
                    return _RawExecResult(exit_code=0, stdout="", stderr="", duration_sec=0.01)
                return _RawExecResult(exit_code=code, stdout="", stderr="", duration_sec=0.1)

            return _fn

        # 1. Mock cgroup memory.peak is recorded as peak_rss_mib
        backend_measured = LocalContainerBackend(
            command_executor=_exec_exit(0),
            cgroup_reader=lambda _cid: ("536870912\n", "low 0\noom 0\noom_kill 0\n"),
        )
        res_ok = backend_measured.run_command(workdir=self.ws, command="echo ok")
        self.assertEqual(res_ok.peak_rss_mib, 512.0)
        self.assertEqual(res_ok.memory_measurement_status, "measured_cgroup")
        self.assertFalse(res_ok.oom_killed)
        self.assertEqual(res_ok.oom_kill_count, 0)
        self.assertEqual(res_ok.termination_category, "normal")

        # 2. Unreadable cgroup -> peak_rss_mib is None ("unmeasured"), NOT client RSS
        backend_unmeasured = LocalContainerBackend(
            command_executor=_exec_exit(0),
            cgroup_reader=lambda _cid: (None, None),
        )
        res_unmeasured = backend_unmeasured.run_command(workdir=self.ws, command="echo ok")
        self.assertIsNone(res_unmeasured.peak_rss_mib)
        self.assertEqual(res_unmeasured.memory_measurement_status, "unmeasured")

        # 3. Bare exit 137 WITHOUT cgroup oom_kill evidence -> NOT OOM, classified as killed_unclassified
        backend_137_no_oom = LocalContainerBackend(
            command_executor=_exec_exit(137),
            cgroup_reader=lambda _cid: ("104857600\n", "oom 0\noom_kill 0\n"),
        )
        res_137_no_oom = backend_137_no_oom.run_command(workdir=self.ws, command="kill -9 $$")
        self.assertEqual(res_137_no_oom.exit_code, 137)
        self.assertFalse(res_137_no_oom.oom_killed)
        self.assertEqual(res_137_no_oom.termination_category, "killed_unclassified")
        self.assertEqual(res_137_no_oom.peak_rss_mib, 100.0)

        # 4. Exit 137 WITH cgroup oom_kill >= 1 -> classified as OOM
        backend_137_oom = LocalContainerBackend(
            command_executor=_exec_exit(137),
            cgroup_reader=lambda _cid: ("6442450944\n", "oom 1\noom_kill 1\n"),
        )
        res_137_oom = backend_137_oom.run_command(workdir=self.ws, command="alloc")
        self.assertEqual(res_137_oom.exit_code, 137)
        self.assertTrue(res_137_oom.oom_killed)
        self.assertEqual(res_137_oom.oom_kill_count, 1)
        self.assertEqual(res_137_oom.termination_category, "oom_killed")

    # --- E3: Timeout stop & remove guarantee and cleanup leak detection ---

    def test_e3_timeout_stops_and_removes_container_and_records_leak_if_rm_fails(self) -> None:
        calls: list[list[str]] = []

        def _timeout_exec(
            argv: list[str],
            cwd: Path | None,
            env: dict[str, str] | None,
            timeout_sec: float | None,
        ) -> _RawExecResult:
            calls.append(list(argv))
            if len(argv) >= 2 and argv[1] == "run":
                return _RawExecResult(
                    exit_code=124,
                    stdout="",
                    stderr="Command timed out after 1.0s",
                    duration_sec=1.0,
                    timed_out=True,
                )
            return _RawExecResult(exit_code=0, stdout="", stderr="", duration_sec=0.05)

        backend = LocalContainerBackend(command_executor=_timeout_exec)
        res = backend.run_command(workdir=self.ws, command="sleep 60", timeout_sec=1.0)

        self.assertEqual(res.exit_code, 124)
        self.assertEqual(res.termination_category, "timeout")
        self.assertIsNotNone(res.container_id)
        self.assertTrue(res.container_cleanup_ok)
        self.assertEqual(res.container_cleanup_detail, "stopped_and_removed")

        cid = res.container_id
        assert cid is not None
        self.assertTrue(any(argv[:2] == ["docker", "run"] and cid in argv for argv in calls))
        self.assertTrue(any(argv[:2] == ["docker", "stop"] and cid in argv for argv in calls))
        self.assertTrue(any(argv[:3] == ["docker", "rm", "-f"] and cid in argv for argv in calls))
        self.assertEqual(len(backend.cleanup_records), 1)
        self.assertTrue(backend.cleanup_records[0]["stop_called"])
        self.assertTrue(backend.cleanup_records[0]["rm_called"])
        self.assertTrue(backend.cleanup_records[0]["cleanup_ok"])

        # Simulate cleanup leak (docker rm -f fails) -> must be detectable
        def _leaky_rm_exec(
            argv: list[str],
            cwd: Path | None,
            env: dict[str, str] | None,
            timeout_sec: float | None,
        ) -> _RawExecResult:
            if len(argv) >= 2 and argv[1] == "rm":
                return _RawExecResult(exit_code=1, stdout="", stderr="device busy", duration_sec=0.01)
            return _RawExecResult(exit_code=0, stdout="", stderr="", duration_sec=0.05)

        leaky_backend = LocalContainerBackend(
            command_executor=_leaky_rm_exec,
            cgroup_reader=lambda _cid: (None, None),
        )
        res_leak = leaky_backend.run_command(workdir=self.ws, command="echo hi")
        self.assertFalse(res_leak.container_cleanup_ok)
        self.assertIn("rm_exit=1", res_leak.container_cleanup_detail)
        self.assertFalse(leaky_backend.cleanup_records[0]["cleanup_ok"])

    # --- E4: Startup memory envelope validation & Gate 1 profile override cap ---

    def test_e4_startup_validation_rejects_excess_memory_and_profile_override_rejected(self) -> None:
        freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
        node_paths = load_node_paths(REPO_ROOT / "config" / "node_paths.yaml")

        # Default config (30 + 6 + 21.4 + 4.0 = 61.4 <= 61.4) passes
        validate_startup_config(freeze_cfg, node_paths)

        # Exceeding experimental slot (30 + 7 + 21.4 + 4.0 = 62.4 > 61.4) is rejected
        freeze_over = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
        freeze_over.budgets.container_memory_limit_gib = 7.0
        with self.assertRaises(StartupConfigValidationError):
            validate_startup_config(freeze_over, node_paths)

        # Lowering OS reservation below 21.4 GiB is rejected
        bad_node_paths = load_node_paths(REPO_ROOT / "config" / "node_paths.yaml")
        bad_node_paths["compute_plane_mode_a"]["os_reserved_ram_gib"] = 10.0
        with self.assertRaises(StartupConfigValidationError):
            validate_startup_config(freeze_cfg, bad_node_paths)

        # CLI run rejects invalid memory envelope with exit code 24
        bad_freeze_path = self.base / "bad_freeze.yaml"
        raw_freeze = yaml.safe_load((REPO_ROOT / "config" / "experiment_freeze.yaml").read_text(encoding="utf-8"))
        raw_freeze["budgets"]["container_memory_limit_gib"] = 8.0
        bad_freeze_path.write_text(yaml.safe_dump(raw_freeze), encoding="utf-8")

        tmp_node_paths_path = self.base / "node_paths.yaml"
        raw_node_paths = yaml.safe_load((REPO_ROOT / "config" / "node_paths.yaml").read_text(encoding="utf-8"))
        raw_node_paths["control_plane"]["base_dir"] = str(self.base)
        raw_node_paths["control_plane"]["db_path"] = str(self.base / "state" / "cli_test.db")
        raw_node_paths["control_plane"]["ledger_repo_dir"] = str(self.base / "cli_ledger")
        tmp_node_paths_path.write_text(yaml.safe_dump(raw_node_paths), encoding="utf-8")

        rc = cli_main(
            [
                "--freeze-config",
                str(bad_freeze_path),
                "--node-paths",
                str(tmp_node_paths_path),
                "run",
            ]
        )
        self.assertEqual(rc, 24)

        # Gate 1 profile exceeding memory_limit_gib is rejected before any step runs
        fake_backend = _SlowDurationFakeBackend([0.1])
        runner = Gate1Runner(
            fake_backend,
            PROTECTED_FILE,
            max_memory_limit_gib=6.0,
            allowed_networks=("none",),
        )

        over_mem_profile = self.base / "over_mem.yaml"
        over_mem_profile.write_text(
            yaml.safe_dump(
                {
                    "task_id": "CG02-01",
                    "container_options": {"network": "none", "memory_limit_gib": 12.0},
                    "steps": [{"name": "step1", "command": "echo hi"}],
                }
            ),
            encoding="utf-8",
        )
        res_mem = runner.run(self.ws, over_mem_profile)
        self.assertFalse(res_mem.passed)
        self.assertIn("GATE1_FAIL:PROFILE_LIMIT_EXCEEDED", res_mem.error_summary)
        self.assertEqual(fake_backend.calls, [])

        # Gate 1 profile overriding network to non-'none' is rejected before any step runs
        over_net_profile = self.base / "over_net.yaml"
        over_net_profile.write_text(
            yaml.safe_dump(
                {
                    "task_id": "CG02-01",
                    "container_options": {"network": "bridge", "memory_limit_gib": 6.0},
                    "steps": [{"name": "step1", "command": "echo hi"}],
                }
            ),
            encoding="utf-8",
        )
        res_net = runner.run(self.ws, over_net_profile)
        self.assertFalse(res_net.passed)
        self.assertIn("GATE1_FAIL:PROFILE_NETWORK_FORBIDDEN", res_net.error_summary)
        self.assertEqual(fake_backend.calls, [])

    # --- E5: Single run-wide budget across multiple Gate 1 steps ---

    def test_e5_multi_step_exceeding_run_budget_cannot_pass(self) -> None:
        multi_step_profile = self.base / "multi_step.yaml"
        multi_step_profile.write_text(
            yaml.safe_dump(
                {
                    "task_id": "CG02-01",
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {"name": "Step 1", "command": "echo s1"},
                        {"name": "Step 2", "command": "echo s2"},
                    ],
                }
            ),
            encoding="utf-8",
        )

        # Direct Gate1Runner check: 2 steps of 6s each exceed a 10s run budget -> must FAIL (TIMEOUT)
        fake_backend = _SlowDurationFakeBackend([6.0, 6.0])
        runner = Gate1Runner(fake_backend, PROTECTED_FILE, max_memory_limit_gib=6.0)
        g1_res = runner.run(self.ws, multi_step_profile, run_budget_sec=10.0)
        self.assertFalse(g1_res.passed)
        self.assertTrue(g1_res.timed_out)
        self.assertEqual(g1_res.exit_code, 124)
        self.assertIn("GATE1_FAIL:RUN_BUDGET_EXCEEDED", g1_res.error_summary)
        # Step 2 received remaining budget (~4s), not the full 10s
        self.assertEqual(len(fake_backend.calls), 2)
        self.assertLess(fake_backend.calls[1]["timeout_sec"], 5.0)

        # End-to-end RunStateMachine check: multi-step exceeding max_wall_time_per_run_sec -> TIMEOUT
        db = SwarmDB(self.base / "state" / "swarm.db")
        db.initialize()
        try:
            sync = LedgerSyncBackup(self.base / "ledger_repo", db)
            sync.ensure_ledger_repo()
            spec_path = self.base / "spec.md"
            spec_path.write_text("Fix Solver.cs\n", encoding="utf-8")
            db.upsert_task(
                TaskRecord(
                    task_id="CG02-01",
                    split="calibration",
                    snapshot_sha="a" * 40,
                    difficulty="S",
                    difficulty_weight=1,
                    spec_path=str(spec_path),
                    gate1_profile_path=str(multi_step_profile),
                    hidden_eval_dir=str(self.base / "hidden_assets" / "CG02-01"),
                )
            )
            freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
            freeze_cfg.budgets.max_wall_time_per_run_sec = 10.0

            sm_backend = _SlowDurationFakeBackend([6.0, 6.0])
            sm = RunStateMachine(
                db=db,
                sync_backup=sync,
                freeze_cfg=freeze_cfg,
                llm_client=MockLLMClient(
                    lambda req: GenerationResponse(
                        file_edits={"src/Solver.cs": "FIXED\n"},
                        prompt_tokens=10,
                        completion_tokens=5,
                        gpu_occupancy_sec=0.1,
                    )
                ),
                gate1_runner=Gate1Runner(sm_backend, PROTECTED_FILE, max_memory_limit_gib=6.0),
                workdirs_root=self.base / "workdirs",
                snapshots_dir=self.base / "snapshots",
            )
            sched = ExperimentScheduler(
                db=db,
                sync=sync,
                freeze_cfg=freeze_cfg,
                freeze_sha256="e" * 64,
                state_machine=sm,
            )
            sched.enqueue_matrix(["CG02-01"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="e5")
            completed = sched.run_all_queued()
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0].agent_verdict, AgentVerdict.TIMEOUT.value)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
