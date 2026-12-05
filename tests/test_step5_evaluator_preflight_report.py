"""Step 5 tests: Hidden Test isolation (AT-03), Pre-flight (AT-05 mock), FP/FN separation (AT-09)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.evaluator import (
    IndependentEvaluator,
    export_blind_rubric_sheet,
    record_rubric_scores,
)
from orchestrator.execution_backend import LocalSubprocessBackend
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
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.hidden_preflight import run_hidden_preflight
from scripts.report_generator import compute_split_report, render_markdown_report
from scripts.snapshot_builder import build_stripped_tarball, materialize_isolated_workspace


def _make_patch(base_repo: Path, new_solver_text: str) -> str:
    tmp = tempfile.TemporaryDirectory()
    try:
        ws = Path(tmp.name) / "ws"
        subprocess.run(["git", "clone", str(base_repo), str(ws)], check=True, capture_output=True)
        (ws / "src" / "Solver.cs").write_text(new_solver_text, encoding="utf-8")
        return subprocess.run(
            ["git", "-C", str(ws), "diff", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    finally:
        tmp.cleanup()


class TestStep5EvaluatorPreflightReport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()

        # Build base repo
        self.src_repo = self.base / "src_repo"
        self.src_repo.mkdir()
        (self.src_repo / "src").mkdir()
        (self.src_repo / "src" / "Solver.cs").write_text("VALUE=0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.src_repo), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.src_repo), "config", "user.name", "t"], check=True)
        subprocess.run(["git", "-C", str(self.src_repo), "config", "user.email", "t@localhost"], check=True)
        subprocess.run(["git", "-C", str(self.src_repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.src_repo), "commit", "-m", "base"], check=True, capture_output=True)

        self.snaps = self.base / "snapshots"
        self.tar_path = build_stripped_tarball(self.src_repo, "HEAD", self.snaps / "EVAL-MOCK.tar")

        # Hidden test asserts VALUE=42 (whereas weak Gate 1 only checks VALUE!=0)
        self.hidden_dir = self.base / "hidden_assets" / "EVAL-MOCK"
        (self.hidden_dir / "overlay" / "tests").mkdir(parents=True)
        (self.hidden_dir / "overlay" / "tests" / "hidden_check.sh").write_text(
            "#!/usr/bin/env bash\ngrep -qx 'VALUE=42' src/Solver.cs\n",
            encoding="utf-8",
        )
        (self.hidden_dir / "eval_config.yaml").write_text(
            yaml.safe_dump({"hidden_test_command": "bash tests/hidden_check.sh"}),
            encoding="utf-8",
        )

        self.profile_path = self.base / "ci.yaml"
        self.profile_path.write_text(
            yaml.safe_dump(
                {
                    "task_id": "EVAL-MOCK",
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": [
                        {"name": "Weak public CI", "command": "grep -q 'VALUE=' src/Solver.cs"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.db.upsert_task(
            TaskRecord(
                task_id="EVAL-MOCK",
                split="evaluation",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(self.base / "spec.md"),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.hidden_dir),
            )
        )

        self.patch_good = _make_patch(self.src_repo, "VALUE=42\n")
        self.patch_bad_fp = _make_patch(self.src_repo, "VALUE=99\n")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_at05_hidden_preflight_valid_and_invalid_cases(self) -> None:
        fix_patch_file = self.base / "known_fix.patch"
        fix_patch_file.write_text(self.patch_good, encoding="utf-8")

        # Valid hidden test: unpatched FAILS, known fix PASSES
        ok_res = run_hidden_preflight(
            task_id="EVAL-MOCK",
            snapshot_tar=self.tar_path,
            hidden_eval_dir=self.hidden_dir,
            known_fix_patch=fix_patch_file,
            test_command="bash tests/hidden_check.sh",
        )
        self.assertTrue(ok_res.passed)
        self.assertTrue(ok_res.unpatched_failed_as_expected)
        self.assertTrue(ok_res.patched_passed_as_expected)

        # Vacuous hidden test (passes even on unpatched base) -> MUST FAIL preflight
        vacuous_res = run_hidden_preflight(
            task_id="EVAL-MOCK",
            snapshot_tar=self.tar_path,
            hidden_eval_dir=self.hidden_dir,
            known_fix_patch=fix_patch_file,
            test_command="true",
        )
        self.assertFalse(vacuous_res.passed)
        self.assertFalse(vacuous_res.unpatched_failed_as_expected)

        # Broken fix patch -> MUST FAIL preflight
        bad_fix = self.base / "bad_fix.patch"
        bad_fix.write_text(self.patch_bad_fp, encoding="utf-8")
        broken_res = run_hidden_preflight(
            task_id="EVAL-MOCK",
            snapshot_tar=self.tar_path,
            hidden_eval_dir=self.hidden_dir,
            known_fix_patch=bad_fix,
            test_command="bash tests/hidden_check.sh",
        )
        self.assertFalse(broken_res.passed)
        self.assertFalse(broken_res.patched_passed_as_expected)

    def test_at03_and_at09_isolation_separation_fp_and_fn_reporting(self) -> None:
        # AT-03 check: isolated snapshot workspace has zero hidden test files
        ws_check = self.base / "gen_ws_check"
        materialize_isolated_workspace(self.tar_path, ws_check)
        self.assertFalse((ws_check / "tests" / "hidden_check.sh").exists())

        def _store_patch(cand_id: str, patch_text: str) -> tuple[str, str]:
            rel = f"patches/{cand_id}.patch"
            abs_p = self.sync.ledger_repo_dir / rel
            abs_p.parent.mkdir(parents=True, exist_ok=True)
            abs_p.write_text(patch_text, encoding="utf-8")
            return rel, hashlib.sha256(patch_text.encode()).hexdigest()

        # Run 1 (G1): CLAIMED_VERIFIED with bad patch -> False Positive (FP)
        p1_rel, p1_sha = _store_patch("cand-g1-fp", self.patch_bad_fp)
        self.db.create_run(
            RunRecord(
                run_id="run-g1-fp",
                experiment_freeze_sha256="e" * 64,
                task_id="EVAL-MOCK",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-g1-fp",
                wall_time_sec=100.0,
                gpu_occupancy_sec=40.0,
                local_prompt_tokens=2000,
                local_completion_tokens=400,
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id="cand-g1-fp",
                run_id="run-g1-fp",
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path=p1_rel,
                patch_sha256=p1_sha,
                gate1_passed=1,
                gate1_duration_sec=5.0,
                gate1_peak_rss_mib=100.0,
                gate2_decision=Gate2Decision.NOT_APPLICABLE.value,
                disposition=CandidateDisposition.SELECTED_FINAL.value,
                rejection_reason=None,
                created_at=utc_now_iso(),
            )
        )

        # Run 2 (G2): Gate 1-passed valid patch was REJECTED_BY_GATE2 (FN!), then iter 2 SELECTED_FINAL (PASS)
        p2_rej_rel, p2_rej_sha = _store_patch("cand-g2-fn", self.patch_good)
        p2_sel_rel, p2_sel_sha = _store_patch("cand-g2-sel", self.patch_good)
        self.db.create_run(
            RunRecord(
                run_id="run-g2-fn",
                experiment_freeze_sha256="e" * 64,
                task_id="EVAL-MOCK",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-g2-sel",
                wall_time_sec=220.0,
                gpu_occupancy_sec=60.0,
                cloud_wait_sec=90.0,
                local_prompt_tokens=3000,
                local_completion_tokens=600,
                retry_count=1,
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id="cand-g2-fn",
                run_id="run-g2-fn",
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path=p2_rej_rel,
                patch_sha256=p2_rej_sha,
                gate1_passed=1,
                gate1_duration_sec=5.0,
                gate1_peak_rss_mib=100.0,
                gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
                disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
                rejection_reason="Overly strict cloud critique",
                created_at=utc_now_iso(),
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id="cand-g2-sel",
                run_id="run-g2-fn",
                iteration_no=2,
                worker_slot="qwen4-slot-1",
                patch_path=p2_sel_rel,
                patch_sha256=p2_sel_sha,
                gate1_passed=1,
                gate1_duration_sec=5.0,
                gate1_peak_rss_mib=100.0,
                gate2_decision=Gate2Decision.APPROVED.value,
                disposition=CandidateDisposition.SELECTED_FINAL.value,
                rejection_reason=None,
                created_at=utc_now_iso(),
            )
        )
        self.sync.commit_ledger("seed patches")

        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        ev_g1 = evaluator.evaluate_run("run-g1-fp")
        ev_g2 = evaluator.evaluate_run("run-g2-fn")

        # AT-03: Every ephemeral evaluation temp directory MUST be deleted immediately
        self.assertEqual(len(evaluator.last_temp_dirs_cleaned), 3)
        for td in evaluator.last_temp_dirs_cleaned:
            self.assertFalse(td.exists())

        # AT-09: Separate agent_verdict vs independent_verdict
        self.assertEqual(self.db.get_run("run-g1-fp").agent_verdict, "CLAIMED_VERIFIED")
        self.assertEqual(self.db.get_run("run-g1-fp").state, "EVALUATED")
        self.assertEqual(ev_g1[0].independent_verdict, "FAIL")

        # Both rejected and selected candidates of G2 were independently evaluated and PASSED
        self.assertEqual({e.candidate_id: e.independent_verdict for e in ev_g2}, {
            "cand-g2-fn": "PASS",
            "cand-g2-sel": "PASS",
        })

        # Claims JSON updated with independent_verdict
        c_g1 = json.loads((self.sync.ledger_repo_dir / "claims" / "run-g1-fp.json").read_text())
        self.assertEqual(c_g1["agent_verdict"], "CLAIMED_VERIFIED")
        self.assertEqual(c_g1["independent_verdict"], "FAIL")

        # Record blind rubric scores & check report
        sheet = export_blind_rubric_sheet(self.db, self.base / "blind_sheet.json")
        self.assertEqual(len(sheet), 3)
        record_rubric_scores(
            self.db, "cand-g2-sel", spec_coverage_score=3, minimality_score=3, root_cause_score=2
        )

        report = compute_split_report(self.db, "evaluation")
        g1_rep = report["arms"]["G1_SINGLE_NO_CLOUD"]
        g2_rep = report["arms"]["G2_SINGLE_WITH_CLOUD"]

        self.assertEqual(g1_rep["planned_runs"], 6)
        self.assertEqual(g1_rep["fp_count"], 1)
        self.assertEqual(g1_rep["fpr"], 1.0)
        self.assertEqual(g1_rep["false_acceptance_rate"], 1.0)
        self.assertEqual(g1_rep["independent_pass_rate"], 0.0)

        # G3: evaluation split uses planned denominator (6/arm); completed-only rate is 1.0
        self.assertEqual(g2_rep["planned_runs"], 6)
        self.assertEqual(g2_rep["independent_pass_rate"], round(1 / 6, 4))
        self.assertEqual(g2_rep["independent_pass_rate_completed"], 1.0)
        self.assertEqual(g2_rep["fp_count"], 0)
        self.assertEqual(g2_rep["false_acceptance_rate"], 0.0)
        self.assertEqual(g2_rep["fn_candidate_count"], 1)
        self.assertEqual(g2_rep["fnr_candidate"], 1.0)
        self.assertEqual(g2_rep["excessive_rejection_rate_candidate"], 1.0)
        # G2: final selection independently PASSED, so NOT a lost-solution run
        self.assertEqual(g2_rep["fn_run_count"], 0)
        self.assertEqual(g2_rep["lost_solution_run_count"], 0)
        self.assertEqual(g2_rep["weighted_value_total"], 3 * (3 + 3 + 2))
        self.assertEqual(g2_rep["weighted_value_scored_count"], 1)
        self.assertEqual(g2_rep["weighted_value_denominator"], 1)
        self.assertEqual(g2_rep["weighted_value_missing_count"], 0)

        md = render_markdown_report(report)
        self.assertIn("G1_SINGLE_NO_CLOUD", md)
        self.assertIn("G2_SINGLE_WITH_CLOUD", md)
        self.assertIn("スロット秒", md)


if __name__ == "__main__":
    unittest.main()
