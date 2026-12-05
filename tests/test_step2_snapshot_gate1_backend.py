"""Step 2 tests: snapshot stripping (AT-02), protected paths (AT-04), Mode A/B (AT-08), OOM."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.config import load_node_paths
from orchestrator.execution_backend import (
    LocalContainerBackend,
    LocalSubprocessBackend,
    RemoteSSHContainerBackend,
    create_execution_backend,
)
from orchestrator.gate1_runner import (
    PROTECTED_PATH_EXIT_CODE,
    Gate1Runner,
    extract_candidate_patch,
)
from orchestrator.models import BudgetsConfig, ExecutionMode
from scripts.snapshot_builder import (
    build_stripped_tarball,
    materialize_isolated_workspace,
    scan_text_for_leakage,
    scan_workspace_for_leakage,
    verify_single_commit_history,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
PROTECTED_SH = REPO_ROOT / "scripts" / "check_protected_paths.sh"


def _init_sample_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".github" / "workflows").mkdir(parents=True)
    (path / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    (path / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (path / ".gitignore").write_text("results/\nbin/\nobj/\n", encoding="utf-8")
    (path / "FootprintSim.sln").write_text("sln\n", encoding="utf-8")
    (path / "scripts").mkdir()
    (path / "scripts" / "check-environment.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (path / "tests").mkdir()
    (path / "tests" / "CoreTests.cs").write_text("// existing test\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "Solver.cs").write_text("public class Solver {}\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "tester"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@localhost"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "commit 1: secret PR #999"], check=True, capture_output=True)
    (path / "src" / "Solver.cs").write_text("public class Solver { public int X = 1; }\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "commit 2: base"], check=True, capture_output=True)


class TestStep2SnapshotGate1Backend(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source_repo = self.base / "source_repo"
        _init_sample_repo(self.source_repo)
        self.profile_path = self.base / "mock_ci.yaml"
        self.profile_path.write_text(
            yaml.safe_dump(
                {
                    "task_id": "MOCK-01",
                    "environment": {"MOCK_ENV": "1"},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {"name": "Step 1 echo", "command": "echo step1-ok"},
                        {"name": "Step 2 check src", "command": "test -f src/Solver.cs"},
                    ],
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_at02_snapshot_stripping_and_leakage_scan(self) -> None:
        base_sha = subprocess.run(
            ["git", "-C", str(self.source_repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        tar_path = build_stripped_tarball(
            self.source_repo, base_sha, self.base / "snapshots" / "MOCK-01.tar"
        )
        ws = self.base / "isolated_ws"
        iso_sha = materialize_isolated_workspace(tar_path, ws)
        self.assertNotEqual(iso_sha, base_sha)

        ok, count = verify_single_commit_history(ws)
        self.assertTrue(ok)
        self.assertEqual(count, 1)

        # Secret commit message from history MUST NOT appear in isolated workspace
        leaks = scan_workspace_for_leakage(ws, ["#999", base_sha])
        self.assertEqual(leaks, [])

        # Leakage scanner catches forbidden terms in PR body
        pr_hits = scan_text_for_leakage("Fix inspired by #999", ["#999"])
        self.assertEqual(pr_hits, ["#999"])

    def test_at04_protected_paths_all_four_patterns_and_shell_script(self) -> None:
        scenarios = [
            ("modify_github_workflow", lambda ws: (ws / ".github" / "workflows" / "ci.yml").write_text("hack\n")),
            ("modify_agents_md", lambda ws: (ws / "AGENTS.md").write_text("relaxed\n")),
            ("modify_existing_test", lambda ws: (ws / "tests" / "CoreTests.cs").write_text("// weakened\n")),
            ("add_untracked_in_protected_dir", lambda ws: (ws / "tests" / "NewSpoofTest.cs").write_text("// new\n")),
            ("add_untracked_in_github", lambda ws: (ws / ".github" / "workflows" / "bypass.yml").write_text("x\n")),
            ("modify_gitignore", lambda ws: (ws / ".gitignore").write_text("tests/\n")),
        ]
        tar_path = build_stripped_tarball(self.source_repo, "HEAD", self.base / "s.tar")
        runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)

        for name, mutate in scenarios:
            with self.subTest(pattern=name):
                ws = self.base / f"ws_{name}"
                materialize_isolated_workspace(tar_path, ws)
                mutate(ws)

                # Python Gate1Runner must reject BEFORE build with exit code 10
                res = runner.run(ws, self.profile_path)
                self.assertFalse(res.passed)
                self.assertEqual(res.exit_code, PROTECTED_PATH_EXIT_CODE)
                self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", res.error_summary)
                self.assertEqual(res.step_logs, [])  # Build steps never executed

                # Standalone shell script must also return exit code 10
                sh_res = subprocess.run(
                    ["bash", str(PROTECTED_SH), str(ws), str(PROTECTED_FILE)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(sh_res.returncode, PROTECTED_PATH_EXIT_CODE)
                self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", sh_res.stderr)

    def test_gate1_passes_valid_src_change_and_extracts_patch_with_new_file(self) -> None:
        tar_path = build_stripped_tarball(self.source_repo, "HEAD", self.base / "ok.tar")
        ws = self.base / "ws_ok"
        materialize_isolated_workspace(tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("public class Solver { public int X = 2; }\n", encoding="utf-8")
        (ws / "src" / "Helper.cs").write_text("public class Helper {}\n", encoding="utf-8")

        runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)
        res = runner.run(ws, self.profile_path)
        self.assertTrue(res.passed)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(len(res.step_logs), 2)

        patch_text, patch_sha = extract_candidate_patch(ws)
        self.assertIn("Solver.cs", patch_text)
        self.assertIn("Helper.cs", patch_text)
        self.assertEqual(len(patch_sha), 64)

    def test_at08_mode_a_and_mode_b_switch_via_config_only(self) -> None:
        node_paths = load_node_paths(REPO_ROOT / "config" / "node_paths.yaml")
        node_paths["compute_plane_mode_b"]["ssh_target"] = "swarm@k8-plus"
        budgets = BudgetsConfig(container_memory_limit_gib=6.0)

        backend_a = create_execution_backend(ExecutionMode.MODE_A_EVO, node_paths, budgets)
        backend_b = create_execution_backend(ExecutionMode.MODE_B_K8_BUILD_SPLIT, node_paths, budgets)

        self.assertIsInstance(backend_a, LocalContainerBackend)
        self.assertIsInstance(backend_b, RemoteSSHContainerBackend)

        cmd_a = backend_a.build_command(workdir=self.base, command="dotnet test")
        cmd_b = backend_b.build_command(workdir=self.base, command="dotnet test")

        self.assertIn("--network=none", cmd_a)
        self.assertIn("--memory=6144m", cmd_a)
        self.assertIn("--memory-swap=6144m", cmd_a)
        self.assertTrue(any(":/nuget_cache:ro" in tok for tok in cmd_a))
        self.assertFalse(any("hidden_assets" in tok for tok in cmd_a))

        self.assertEqual(cmd_b[0], "ssh")
        self.assertIn("swarm@k8-plus", cmd_b)
        self.assertIn("--network=none", cmd_b[-1])

    def test_gate1_detects_oom_kill_exit_137(self) -> None:
        tar_path = build_stripped_tarball(self.source_repo, "HEAD", self.base / "oom.tar")
        ws = self.base / "ws_oom"
        materialize_isolated_workspace(tar_path, ws)
        runner = Gate1Runner(
            LocalSubprocessBackend(simulated_oom_command_substring="step1-ok"),
            PROTECTED_FILE,
        )
        res = runner.run(ws, self.profile_path)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, 137)
        self.assertTrue(res.oom_killed)


if __name__ == "__main__":
    unittest.main()
