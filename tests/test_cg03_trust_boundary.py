"""CG-03 trust boundary regression & counterexample tests (R1-R4).

Covers:
- R1: Committed protected modification, ignored protected file, nested build config under src/,
      and symlinks in workdir (verified on both Gate1Runner and scripts/check_protected_paths.sh).
- R2: Mechanical enforcement of write scope (src/ only) in state_machine._apply_file_edits and RunStateMachine.
- R3: Pre-Gate1 patch extraction and post-Gate1 workdir state consistency check.
- R4: Rejection of empty Gate 1 profile steps in both Gate1Runner and IndependentEvaluator.
- Normal case: Valid src/-only change passes Gate 1, shell check, and RunStateMachine.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.config import load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.evaluator import (
    EvaluationError,
    EvaluationFailureCategory,
    IndependentEvaluator,
)
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import (
    PROTECTED_PATH_EXIT_CODE,
    WORKDIR_MISMATCH_EXIT_CODE,
    Gate1Runner,
    extract_candidate_patch,
)
from orchestrator.llm_client import GenerationResponse, MockLLMClient
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    Gate2Decision,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.scheduler import ExperimentScheduler
from orchestrator.state_machine import RunStateMachine, _apply_file_edits
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball, materialize_isolated_workspace

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
PROTECTED_SH = REPO_ROOT / "scripts" / "check_protected_paths.sh"


def _init_sample_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".github" / "workflows").mkdir(parents=True)
    (path / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    (path / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (path / ".gitignore").write_text("results/\nbin/\nobj/\ntests/ignored_*\n", encoding="utf-8")
    (path / "FootprintSim.sln").write_text("sln\n", encoding="utf-8")
    (path / "scripts").mkdir()
    (path / "scripts" / "check-environment.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (path / "tests").mkdir()
    (path / "tests" / "CoreTests.cs").write_text("// existing test\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "tester"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@localhost"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "base"], check=True, capture_output=True)


class TestCG03TrustBoundary(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.source_repo = self.base / "source_repo"
        _init_sample_repo(self.source_repo)
        self.snapshots_dir = self.base / "snapshots"
        self.tar_path = build_stripped_tarball(
            self.source_repo, "HEAD", self.snapshots_dir / "CG03-01.tar"
        )
        self.profile_path = self.base / "ci.yaml"
        self.profile_path.write_text(
            yaml.safe_dump(
                {
                    "task_id": "CG03-01",
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {"name": "Check fixed", "command": "grep -q FIXED src/Solver.cs"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_shell_checker(self, ws: Path, base_sha: str | None = None) -> subprocess.CompletedProcess[str]:
        cmd = ["bash", str(PROTECTED_SH), str(ws), str(PROTECTED_FILE)]
        if base_sha is not None:
            cmd.append(base_sha)
        return subprocess.run(cmd, capture_output=True, text=True)

    def test_r1_committed_protected_change_fails(self) -> None:
        ws = self.base / "ws_committed"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "tests" / "CoreTests.cs").write_text("// tampered and committed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws), "add", "tests/CoreTests.cs"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(ws), "commit", "-m", "sneaky commit"],
            check=True,
            capture_output=True,
        )

        # Both with explicit base_sha and default root-commit resolution must fail
        for bsha in (base_sha, None):
            res = self.runner.run(ws, self.profile_path, base_sha=bsha)
            self.assertFalse(res.passed)
            self.assertEqual(res.exit_code, PROTECTED_PATH_EXIT_CODE)
            self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", res.error_summary)
            self.assertEqual(res.step_logs, [])

            sh_res = self._run_shell_checker(ws, bsha)
            self.assertEqual(sh_res.returncode, PROTECTED_PATH_EXIT_CODE)
            self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", sh_res.stderr)

    def test_r1_ignored_new_file_matching_protected_pattern_fails(self) -> None:
        ws = self.base / "ws_ignored"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        # Matches .gitignore ("tests/ignored_*") AND protected pattern ("^tests/")
        (ws / "tests" / "ignored_bypass.cs").write_text("// hidden by gitignore\n", encoding="utf-8")

        res = self.runner.run(ws, self.profile_path, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, PROTECTED_PATH_EXIT_CODE)
        self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", res.error_summary)
        self.assertEqual(res.step_logs, [])

        sh_res = self._run_shell_checker(ws, base_sha)
        self.assertEqual(sh_res.returncode, PROTECTED_PATH_EXIT_CODE)
        self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", sh_res.stderr)

    def test_r1_nested_build_config_under_src_fails(self) -> None:
        cases = [
            ("nested_targets", "src/Directory.Build.targets"),
            ("nested_props", "src/sub/Directory.Build.props"),
            ("custom_targets", "src/sub/inject.targets"),
            ("custom_props", "src/sub/inject.props"),
        ]
        for name, rel_path in cases:
            with self.subTest(case=name):
                ws = self.base / f"ws_{name}"
                base_sha = materialize_isolated_workspace(self.tar_path, ws)
                target = ws / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("<Project />\n", encoding="utf-8")

                res = self.runner.run(ws, self.profile_path, base_sha=base_sha)
                self.assertFalse(res.passed)
                self.assertEqual(res.exit_code, PROTECTED_PATH_EXIT_CODE)
                self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", res.error_summary)
                self.assertEqual(res.step_logs, [])

                sh_res = self._run_shell_checker(ws, base_sha)
                self.assertEqual(sh_res.returncode, PROTECTED_PATH_EXIT_CODE)
                self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", sh_res.stderr)

    def test_r1_symlink_to_protected_target_fails(self) -> None:
        ws = self.base / "ws_symlink"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        os.symlink(ws / "tests" / "CoreTests.cs", ws / "src" / "link_to_test.cs")

        res = self.runner.run(ws, self.profile_path, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, PROTECTED_PATH_EXIT_CODE)
        self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", res.error_summary)
        self.assertEqual(res.step_logs, [])

        sh_res = self._run_shell_checker(ws, base_sha)
        self.assertEqual(sh_res.returncode, PROTECTED_PATH_EXIT_CODE)
        self.assertIn("GATE1_FAIL:PROTECTED_PATH_TOUCHED", sh_res.stderr)

    def test_r2_write_scope_mechanically_enforced_to_src_only(self) -> None:
        ws = self.base / "ws_write_scope"
        materialize_isolated_workspace(self.tar_path, ws)

        # Direct helper rejects paths outside src/
        for forbidden in (
            "tests/CoreTests.cs",
            "AGENTS.md",
            ".gitignore",
            "../escape.cs",
            "/tmp/abs.cs",
            "src/../tests/CoreTests.cs",
            "src",
        ):
            with self.subTest(path=forbidden):
                with self.assertRaises(ValueError):
                    _apply_file_edits(ws, {forbidden: "tampered\n"})

        # Verify original protected file was never modified
        self.assertEqual((ws / "tests" / "CoreTests.cs").read_text(encoding="utf-8"), "// existing test\n")

        # Valid edit under src/ succeeds
        _apply_file_edits(ws, {"src/Solver.cs": "FIXED\n"})
        self.assertEqual((ws / "src" / "Solver.cs").read_text(encoding="utf-8"), "FIXED\n")

        # End-to-end RunStateMachine rejects out-of-scope write without mutating workdir
        db = SwarmDB(self.base / "state_r2" / "swarm.db")
        db.initialize()
        try:
            sync = LedgerSyncBackup(self.base / "ledger_r2", db)
            sync.ensure_ledger_repo()
            spec_path = self.base / "spec_r2.md"
            spec_path.write_text("Fix Solver.cs\n", encoding="utf-8")
            db.upsert_task(
                TaskRecord(
                    task_id="CG03-01",
                    split="calibration",
                    snapshot_sha="a" * 40,
                    difficulty="S",
                    difficulty_weight=1,
                    spec_path=str(spec_path),
                    gate1_profile_path=str(self.profile_path),
                    hidden_eval_dir=str(self.base / "hidden_r2"),
                )
            )
            freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
            sm = RunStateMachine(
                db=db,
                sync_backup=sync,
                freeze_cfg=freeze_cfg,
                llm_client=MockLLMClient(
                    lambda req: GenerationResponse(
                        file_edits={"tests/CoreTests.cs": "// hacked\n"},
                        prompt_tokens=10,
                        completion_tokens=5,
                        gpu_occupancy_sec=0.1,
                    )
                ),
                gate1_runner=self.runner,
                workdirs_root=self.base / "workdirs_r2",
                snapshots_dir=self.snapshots_dir,
            )
            sched = ExperimentScheduler(
                db=db,
                sync=sync,
                freeze_cfg=freeze_cfg,
                freeze_sha256="a" * 64,
                state_machine=sm,
            )
            sched.enqueue_matrix(["CG03-01"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="r2")
            run_rec = sched.run_all_queued()[0]
            self.assertEqual(run_rec.agent_verdict, AgentVerdict.EXHAUSTED.value)
            cands = db.list_candidates_for_run(run_rec.run_id)
            self.assertGreaterEqual(len(cands), 1)
            for c in cands:
                self.assertEqual(c.gate1_passed, 0)
                self.assertEqual(c.disposition, CandidateDisposition.REJECTED_BY_GATE1.value)
                self.assertIn("WRITE_SCOPE_VIOLATION", c.rejection_reason or "")
        finally:
            db.close()

    def test_r4_empty_gate1_profile_steps_fails_in_runner_and_evaluator(self) -> None:
        empty_profile = self.base / "empty_ci.yaml"
        empty_profile.write_text(
            yaml.safe_dump(
                {
                    "task_id": "CG03-01",
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [],
                }
            ),
            encoding="utf-8",
        )

        # 1. Gate1Runner must fail on empty steps
        ws = self.base / "ws_empty_steps"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")
        res = self.runner.run(ws, empty_profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertNotEqual(res.exit_code, 0)
        self.assertIn("EMPTY_PROFILE_STEPS", res.error_summary)

        # 2. IndependentEvaluator must also fail on empty steps
        db = SwarmDB(self.base / "state_r4" / "swarm.db")
        db.initialize()
        try:
            sync = LedgerSyncBackup(self.base / "ledger_r4", db)
            sync.ensure_ledger_repo()
            hidden_dir = self.base / "hidden_r4"
            hidden_overlay = hidden_dir / "overlay" / "tests"
            hidden_overlay.mkdir(parents=True)
            (hidden_overlay / "HiddenDummyTests.cs").write_text(
                "// dummy hidden test asset\n",
                encoding="utf-8",
            )
            (hidden_dir / "eval_config.yaml").write_text(
                yaml.safe_dump({"hidden_test_command": "grep -q FIXED src/Solver.cs"}),
                encoding="utf-8",
            )
            db.upsert_task(
                TaskRecord(
                    task_id="CG03-01",
                    split="evaluation",
                    snapshot_sha="a" * 40,
                    difficulty="S",
                    difficulty_weight=1,
                    spec_path=str(self.base / "spec_r4.md"),
                    gate1_profile_path=str(empty_profile),
                    hidden_eval_dir=str(hidden_dir),
                )
            )
            patch_text, patch_sha = extract_candidate_patch(ws, base_sha=base_sha)
            patch_rel = "patches/cand-r4.patch"
            patch_abs = sync.ledger_repo_dir / patch_rel
            patch_abs.parent.mkdir(parents=True, exist_ok=True)
            patch_abs.write_text(patch_text, encoding="utf-8")
            self.assertEqual(hashlib.sha256(patch_abs.read_bytes()).hexdigest(), patch_sha)

            db.create_run(
                RunRecord(
                    run_id="run-r4",
                    experiment_freeze_sha256="b" * 64,
                    task_id="CG03-01",
                    arm=Arm.G1_SINGLE_NO_CLOUD.value,
                    state=RunState.COMPLETED_AGENT_PHASE.value,
                    agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                    selected_candidate_id="cand-r4",
                )
            )
            db.insert_candidate(
                CandidateRecord(
                    candidate_id="cand-r4",
                    run_id="run-r4",
                    iteration_no=1,
                    worker_slot="qwen4-slot-1",
                    patch_path=patch_rel,
                    patch_sha256=patch_sha,
                    gate1_passed=1,
                    gate1_duration_sec=0.1,
                    gate1_peak_rss_mib=10.0,
                    gate2_decision=Gate2Decision.NOT_APPLICABLE.value,
                    disposition=CandidateDisposition.SELECTED_FINAL.value,
                    rejection_reason=None,
                    created_at=utc_now_iso(),
                )
            )
            sync.commit_ledger("seed r4 patch")

            evaluator = IndependentEvaluator(
                db=db,
                sync_backup=sync,
                backend=LocalSubprocessBackend(),
                snapshots_dir=self.snapshots_dir,
            )
            with self.assertRaises(EvaluationError) as ctx:
                evaluator.evaluate_run("run-r4")
            self.assertEqual(ctx.exception.failure_category, EvaluationFailureCategory.CONFIG_ERROR)
            self.assertIn("steps", str(ctx.exception))
            self.assertIn("empty", str(ctx.exception).lower())
        finally:
            db.close()

    def test_r3_workdir_mutation_during_gate1_fails_as_mismatch(self) -> None:
        # Profile step mutates workdir (leaves behind a hidden/ignored artifact or edits file)
        mutating_profile = self.base / "mutating_ci.yaml"
        mutating_profile.write_text(
            yaml.safe_dump(
                {
                    "task_id": "CG03-01",
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {
                            "name": "Check and leave artifact",
                            "command": "grep -q FIXED src/Solver.cs && mkdir -p bin && echo dirty > bin/artifact.tmp",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        # 1. Gate1Runner detects post-run workdir drift (even ignored build artifact)
        ws = self.base / "ws_r3"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")
        res = self.runner.run(ws, mutating_profile, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertEqual(res.exit_code, WORKDIR_MISMATCH_EXIT_CODE)
        self.assertIn("WORKDIR_STATE_MISMATCH", res.error_summary)

        # 2. RunStateMachine saves pre-Gate1 patch and rejects candidate on post-Gate1 workdir drift
        db = SwarmDB(self.base / "state_r3" / "swarm.db")
        db.initialize()
        try:
            sync = LedgerSyncBackup(self.base / "ledger_r3", db)
            sync.ensure_ledger_repo()
            spec_path = self.base / "spec_r3.md"
            spec_path.write_text("Fix Solver.cs\n", encoding="utf-8")
            db.upsert_task(
                TaskRecord(
                    task_id="CG03-01",
                    split="calibration",
                    snapshot_sha="a" * 40,
                    difficulty="S",
                    difficulty_weight=1,
                    spec_path=str(spec_path),
                    gate1_profile_path=str(mutating_profile),
                    hidden_eval_dir=str(self.base / "hidden_r3"),
                )
            )
            freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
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
                gate1_runner=self.runner,
                workdirs_root=self.base / "workdirs_r3",
                snapshots_dir=self.snapshots_dir,
            )
            sched = ExperimentScheduler(
                db=db,
                sync=sync,
                freeze_cfg=freeze_cfg,
                freeze_sha256="c" * 64,
                state_machine=sm,
            )
            sched.enqueue_matrix(["CG03-01"], arms=[Arm.G1_SINGLE_NO_CLOUD], run_prefix="r3")
            run_rec = sched.run_all_queued()[0]
            self.assertEqual(run_rec.agent_verdict, AgentVerdict.EXHAUSTED.value)
            cands = db.list_candidates_for_run(run_rec.run_id)
            self.assertGreaterEqual(len(cands), 1)
            for c in cands:
                self.assertEqual(c.gate1_passed, 0)
                self.assertEqual(c.disposition, CandidateDisposition.REJECTED_BY_GATE1.value)
                self.assertIn("WORKDIR_STATE_MISMATCH", c.rejection_reason or "")
                # Saved patch was extracted BEFORE Gate 1 ran and does not contain post-run artifact
                saved_patch = (sync.ledger_repo_dir / c.patch_path).read_text(encoding="utf-8")
                self.assertIn("FIXED", saved_patch)
                self.assertNotIn("artifact.tmp", saved_patch)
        finally:
            db.close()

    def test_normal_allowed_src_only_change_passes(self) -> None:
        ws = self.base / "ws_normal"
        base_sha = materialize_isolated_workspace(self.tar_path, ws)
        (ws / "src" / "Solver.cs").write_text("FIXED\n", encoding="utf-8")
        (ws / "src" / "Helper.cs").write_text("public class Helper {}\n", encoding="utf-8")

        res = self.runner.run(ws, self.profile_path, base_sha=base_sha)
        self.assertTrue(res.passed)
        self.assertEqual(res.exit_code, 0)

        sh_res = self._run_shell_checker(ws, base_sha)
        self.assertEqual(sh_res.returncode, 0)


if __name__ == "__main__":
    unittest.main()
