"""CG-06 counterexample and regression tests for reporting (G1-G5) and freeze manifest (G6-G7)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from orchestrator.config import (
    FREEZE_MANIFEST_VERSION,
    build_freeze_manifest,
    compute_experiment_freeze_sha256,
    compute_freeze_manifest_sha256,
    load_experiment_freeze,
)
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    Gate2Decision,
    IndependentEvaluationRecord,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.scheduler import (
    ExperimentScheduler,
    FreezeManifestMismatchError,
)
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.report_generator import compute_split_report, render_markdown_report

REPO_ROOT = Path(__file__).resolve().parent.parent


class _InMemoryReportDB:
    """Minimal SwarmDB-compatible stub allowing NULL token fields to test G4 behavior."""

    def __init__(
        self,
        tasks: list[TaskRecord],
        runs: list[RunRecord],
        candidates: list[CandidateRecord] | None = None,
        evaluations: list[IndependentEvaluationRecord] | None = None,
    ) -> None:
        self._tasks = tasks
        self._runs = runs
        self._candidates = candidates or []
        self._evaluations = evaluations or []

    def list_tasks(self, split: str | None = None) -> list[TaskRecord]:
        if split is None:
            return list(self._tasks)
        return [t for t in self._tasks if t.split == split]

    def list_runs(self, state: str | None = None) -> list[RunRecord]:
        if state is None:
            return list(self._runs)
        return [r for r in self._runs if r.state == state]

    def list_independent_evaluations(
        self, run_id: str | None = None
    ) -> list[IndependentEvaluationRecord]:
        if run_id is None:
            return list(self._evaluations)
        return [e for e in self._evaluations if e.run_id == run_id]

    def list_candidates_for_run(self, run_id: str) -> list[CandidateRecord]:
        return [c for c in self._candidates if c.run_id == run_id]


class _RecordingStateMachine:
    """Dummy state machine that records executed run_ids without running external commands."""

    def __init__(self, db: SwarmDB) -> None:
        self.db = db
        self.executed_run_ids: list[str] = []

    def execute_run(self, run_id: str) -> RunRecord:
        self.executed_run_ids.append(run_id)
        self.db.update_run_state(
            run_id,
            state=RunState.COMPLETED_AGENT_PHASE.value,
            agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
            finished_at=utc_now_iso(),
        )
        run = self.db.get_run(run_id)
        assert run is not None
        return run


class TestCG06ReportingAndFreeze(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.freeze_hash = "f" * 64

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_eval_task(self, task_id: str, difficulty: str = "M", weight: int = 3) -> None:
        self.db.upsert_task(
            TaskRecord(
                task_id=task_id,
                split="evaluation",
                snapshot_sha="a" * 40,
                difficulty=difficulty,
                difficulty_weight=weight,
                spec_path=str(self.base / f"{task_id}_spec.md"),
                gate1_profile_path=str(self.base / f"{task_id}_ci.yaml"),
                hidden_eval_dir=str(self.base / "hidden" / task_id),
            )
        )

    def _seed_candidate(
        self,
        candidate_id: str,
        run_id: str,
        *,
        iteration_no: int = 1,
        gate1_passed: int = 1,
        disposition: str = CandidateDisposition.SELECTED_FINAL.value,
        gate2_decision: str = Gate2Decision.NOT_APPLICABLE.value,
    ) -> None:
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id=candidate_id,
                run_id=run_id,
                iteration_no=iteration_no,
                worker_slot="qwen4-slot-1",
                patch_path=f"patches/{candidate_id}.patch",
                patch_sha256="1" * 64,
                gate1_passed=gate1_passed,
                gate1_duration_sec=1.0,
                gate1_peak_rss_mib=64.0,
                gate2_decision=gate2_decision,
                disposition=disposition,
                rejection_reason=None,
                created_at=utc_now_iso(),
            )
        )

    def _seed_eval(
        self,
        candidate_id: str,
        run_id: str,
        verdict: str,
        *,
        scores: tuple[int, int, int] | None = None,
    ) -> None:
        self.db.insert_independent_evaluation(
            IndependentEvaluationRecord(
                candidate_id=candidate_id,
                run_id=run_id,
                evaluated_patch_sha256="1" * 64,
                hidden_tests_passed=1 if verdict == "PASS" else 0,
                ci_full_harness_passed=1 if verdict == "PASS" else 0,
                spec_coverage_score=scores[0] if scores else None,
                minimality_score=scores[1] if scores else None,
                root_cause_score=scores[2] if scores else None,
                independent_verdict=verdict,
                evaluator_log_path=f"audit/eval_{candidate_id}.log",
                evaluated_at=utc_now_iso(),
            )
        )

    # --- G1 Counterexample 1: Unevaluated accepted must NOT inflate False Acceptance Rate ---
    def test_g1_unevaluated_accepted_excluded_from_false_acceptance_rate(self) -> None:
        self._seed_eval_task("EVAL-01")
        self._seed_eval_task("EVAL-02")

        # G1 arm: 1 CLAIMED_VERIFIED run with NO independent evaluation (classic FPR=1.0 bug counterexample)
        self.db.create_run(
            RunRecord(
                run_id="run-eval-01-g1",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-01",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-g1-uneval",
            )
        )
        self._seed_candidate("cand-g1-uneval", "run-eval-01-g1")

        # G2 arm: 1 evaluated PASS + 1 unevaluated CLAIMED_VERIFIED
        self.db.create_run(
            RunRecord(
                run_id="run-eval-01-g2",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-g2-pass",
            )
        )
        self._seed_candidate("cand-g2-pass", "run-eval-01-g2")
        self._seed_eval("cand-g2-pass", "run-eval-01-g2", "PASS")

        self.db.create_run(
            RunRecord(
                run_id="run-eval-02-g2",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-02",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-g2-uneval",
            )
        )
        self._seed_candidate("cand-g2-uneval", "run-eval-02-g2")

        report = compute_split_report(self.db, "evaluation")
        g1 = report["arms"][Arm.G1_SINGLE_NO_CLOUD.value]
        g2 = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]

        # Unevaluated accepted is NOT counted as FP and NOT in denominator (no FPR=1.0 artifact)
        self.assertEqual(g1["claimed_verified_count"], 1)
        self.assertEqual(g1["evaluated_accepted_count"], 0)
        self.assertEqual(g1["unevaluated_accepted_count"], 1)
        self.assertEqual(g1["accepted_evaluation_coverage"], 0.0)
        self.assertEqual(g1["false_acceptance_count"], 0)
        self.assertIsNone(g1["false_acceptance_rate"])
        self.assertIsNone(g1["fpr"])

        # G2 has 1 evaluated PASS and 1 unevaluated -> 0/1 = 0.0, coverage 0.5
        self.assertEqual(g2["claimed_verified_count"], 2)
        self.assertEqual(g2["evaluated_accepted_count"], 1)
        self.assertEqual(g2["unevaluated_accepted_count"], 1)
        self.assertEqual(g2["accepted_evaluation_coverage"], 0.5)
        self.assertEqual(g2["false_acceptance_count"], 0)
        self.assertEqual(g2["false_acceptance_rate"], 0.0)

        # Markdown renders cleanly with None rates and distinguishes from classical FPR
        md = render_markdown_report(report)
        self.assertIn("False Acceptance Rate (誤受理率)", md)
        self.assertIn("distinct from classical FPR", md)

    # --- G1 Counterexample 2: Missing rejected candidate excluded from Excessive Rejection denominator ---
    def test_g1_missing_rejected_candidate_excluded_from_excessive_rejection_denominator(self) -> None:
        self._seed_eval_task("EVAL-01")
        self.db.create_run(
            RunRecord(
                run_id="run-eval-01-g2",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.EXHAUSTED.value,
                selected_candidate_id=None,
            )
        )
        # 1 evaluated PASS rejected candidate + 1 unevaluated (missing) rejected candidate
        self._seed_candidate(
            "cand-rej-pass",
            "run-eval-01-g2",
            iteration_no=1,
            disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
            gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
        )
        self._seed_candidate(
            "cand-rej-missing",
            "run-eval-01-g2",
            iteration_no=2,
            disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
            gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
        )
        self._seed_eval("cand-rej-pass", "run-eval-01-g2", "PASS")

        report = compute_split_report(self.db, "evaluation")
        g2 = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]

        self.assertEqual(g2["rejected_gate1_passed_candidates"], 2)
        self.assertEqual(g2["evaluated_eligible_rejected_count"], 1)
        self.assertEqual(g2["unevaluated_eligible_rejected_count"], 1)
        self.assertEqual(g2["rejected_evaluation_coverage"], 0.5)
        self.assertEqual(g2["excessive_rejection_candidate_count"], 1)
        # Denominator excludes missing candidate -> 1/1 = 1.0 (NOT 1/2 = 0.5)
        self.assertEqual(g2["excessive_rejection_rate_candidate"], 1.0)
        self.assertEqual(g2["fnr_candidate"], 1.0)

    # --- G2 Counterexample: Final PASS run is NOT a lost-solution run ---
    def test_g2_final_pass_run_not_counted_as_lost_solution_and_final_fail_is_counted(self) -> None:
        self._seed_eval_task("EVAL-01")
        self._seed_eval_task("EVAL-02")

        # Run 1: rejected candidate PASS, final selected candidate ALSO PASS -> NOT lost solution
        self.db.create_run(
            RunRecord(
                run_id="run-eval-01-g4",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-01",
                arm=Arm.G4_MULTI_WITH_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-r1-sel",
            )
        )
        self._seed_candidate(
            "cand-r1-rej",
            "run-eval-01-g4",
            iteration_no=1,
            disposition=CandidateDisposition.DISCARDED_BY_SELECTOR.value,
        )
        self._seed_candidate("cand-r1-sel", "run-eval-01-g4", iteration_no=2)
        self._seed_eval("cand-r1-rej", "run-eval-01-g4", "PASS")
        self._seed_eval("cand-r1-sel", "run-eval-01-g4", "PASS")

        # Run 2: rejected candidate PASS, final selected candidate FAIL -> IS lost solution
        self.db.create_run(
            RunRecord(
                run_id="run-eval-02-g4",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-02",
                arm=Arm.G4_MULTI_WITH_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-r2-sel",
            )
        )
        self._seed_candidate(
            "cand-r2-rej",
            "run-eval-02-g4",
            iteration_no=1,
            disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
            gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
        )
        self._seed_candidate("cand-r2-sel", "run-eval-02-g4", iteration_no=2)
        self._seed_eval("cand-r2-rej", "run-eval-02-g4", "PASS")
        self._seed_eval("cand-r2-sel", "run-eval-02-g4", "FAIL")

        report = compute_split_report(self.db, "evaluation")
        g4 = report["arms"][Arm.G4_MULTI_WITH_CLOUD.value]

        # Candidate-level excessive rejection sees both rejected PASS candidates (2/2)
        self.assertEqual(g4["excessive_rejection_candidate_count"], 2)
        # Run-level lost solution counts ONLY Run 2 (1/2 = 0.5), NOT Run 1
        self.assertEqual(g4["lost_solution_run_count"], 1)
        self.assertEqual(g4["fn_run_count"], 1)
        self.assertEqual(g4["lost_solution_run_rate"], 0.5)

    # --- G3: Filtering by freeze hash + completed state, planned denominator 6/arm, separate accounting ---
    def test_g3_filtering_freeze_hash_completed_state_planned_denominator_and_separate_accounting(
        self,
    ) -> None:
        for i in range(1, 5):
            self._seed_eval_task(f"EVAL-0{i}")

        # 1. Eligible completed PASS run (target freeze hash)
        self.db.create_run(
            RunRecord(
                run_id="run-eval-01-g1",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-01",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-ok",
            )
        )
        self._seed_candidate("cand-ok", "run-eval-01-g1")
        self._seed_eval("cand-ok", "run-eval-01-g1", "PASS")

        # 2. Operational failure run (completed state, TIMEOUT) -> tracked separately
        self.db.create_run(
            RunRecord(
                run_id="run-eval-02-g1",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-02",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                agent_verdict=AgentVerdict.TIMEOUT.value,
            )
        )

        # 3. Incomplete run (GENERATING) -> excluded from aggregation and reported separately
        self.db.create_run(
            RunRecord(
                run_id="run-eval-03-g1",
                experiment_freeze_sha256=self.freeze_hash,
                task_id="EVAL-03",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.GENERATING.value,
            )
        )

        # 4. Different freeze hash run -> excluded when target freeze hash is specified
        self.db.create_run(
            RunRecord(
                run_id="run-eval-04-g1",
                experiment_freeze_sha256="0" * 64,
                task_id="EVAL-04",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-other-freeze",
            )
        )
        self._seed_candidate("cand-other-freeze", "run-eval-04-g1")
        self._seed_eval("cand-other-freeze", "run-eval-04-g1", "PASS")

        # Without explicit freeze_sha256, mixed hashes must fail-closed
        with self.assertRaises(ValueError):
            compute_split_report(self.db, "evaluation")

        report = compute_split_report(self.db, "evaluation", freeze_sha256=self.freeze_hash)
        g1 = report["arms"][Arm.G1_SINGLE_NO_CLOUD.value]

        self.assertEqual(report["target_freeze_sha256"], self.freeze_hash)
        self.assertEqual(report["planned_runs_per_arm"], 6)
        self.assertEqual(g1["planned_runs"], 6)
        self.assertEqual(g1["completed_runs"], 2)  # EVAL-01 (PASS) + EVAL-02 (TIMEOUT)
        self.assertEqual(g1["missing_run_count"], 4)  # 6 planned - 2 completed
        self.assertEqual(g1["incomplete_run_count"], 1)
        self.assertEqual(g1["freeze_hash_mismatch_count"], 1)
        self.assertEqual(g1["operational_failure_count"], 1)
        self.assertEqual(g1["operational_failure_breakdown"][AgentVerdict.TIMEOUT.value], 1)
        # Independent Pass Rate uses planned denominator (6), NOT executed count (2)
        self.assertEqual(g1["independent_pass_count"], 1)
        self.assertEqual(g1["independent_pass_rate"], round(1 / 6, 4))
        self.assertEqual(len(report["excluded_runs"]["freeze_hash_mismatch"]), 1)
        self.assertEqual(len(report["excluded_runs"]["incomplete"]), 1)
        self.assertEqual(len(report["operational_failure_runs"]), 1)

    # --- G4 & G5: NULL token missingness vs observed 0, Weighted Value counts, Slot-Seconds ---
    def test_g4_token_missing_null_distinguished_from_observed_zero_and_slot_seconds(self) -> None:
        task1 = TaskRecord(
            task_id="EVAL-01",
            split="evaluation",
            snapshot_sha="a" * 40,
            difficulty="M",
            difficulty_weight=3,
            spec_path="spec1.md",
            gate1_profile_path="ci1.yaml",
            hidden_eval_dir="hidden1",
        )
        task2 = TaskRecord(
            task_id="EVAL-02",
            split="evaluation",
            snapshot_sha="a" * 40,
            difficulty="S",
            difficulty_weight=1,
            spec_path="spec2.md",
            gate1_profile_path="ci2.yaml",
            hidden_eval_dir="hidden2",
        )
        # G1: observed 0 tokens (NOT missing!)
        run_g1_zero = RunRecord(
            run_id="run-eval-01-g1",
            experiment_freeze_sha256=self.freeze_hash,
            task_id="EVAL-01",
            arm=Arm.G1_SINGLE_NO_CLOUD.value,
            state=RunState.EVALUATED.value,
            agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
            selected_candidate_id="cand-g1",
            wall_time_sec=50.0,
            gpu_occupancy_sec=32.5,
            cloud_wait_sec=0.0,
            local_prompt_tokens=0,
            local_completion_tokens=0,
            cloud_prompt_tokens=0,
            cloud_completion_tokens=0,
        )
        # G2: NULL (missing) tokens on run 1, and observed tokens on run 2 (mixed coverage = 0.5)
        run_g2_null = RunRecord(
            run_id="run-eval-01-g2",
            experiment_freeze_sha256=self.freeze_hash,
            task_id="EVAL-01",
            arm=Arm.G2_SINGLE_WITH_CLOUD.value,
            state=RunState.EVALUATED.value,
            agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
            selected_candidate_id="cand-g2-1",
            wall_time_sec=80.0,
            gpu_occupancy_sec=40.0,
            cloud_wait_sec=25.0,
            local_prompt_tokens=None,  # type: ignore[arg-type]
            local_completion_tokens=None,  # type: ignore[arg-type]
            cloud_prompt_tokens=None,  # type: ignore[arg-type]
            cloud_completion_tokens=None,  # type: ignore[arg-type]
        )
        run_g2_obs = RunRecord(
            run_id="run-eval-02-g2",
            experiment_freeze_sha256=self.freeze_hash,
            task_id="EVAL-02",
            arm=Arm.G2_SINGLE_WITH_CLOUD.value,
            state=RunState.EVALUATED.value,
            agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
            selected_candidate_id="cand-g2-2",
            wall_time_sec=60.0,
            gpu_occupancy_sec=20.0,
            cloud_wait_sec=15.0,
            local_prompt_tokens=1000,
            local_completion_tokens=200,
            cloud_prompt_tokens=None,  # type: ignore[arg-type]
            cloud_completion_tokens=None,  # type: ignore[arg-type]
        )
        # Only cand-g2-1 has rubric scores; cand-g2-2 has missing rubric scores
        evals = [
            IndependentEvaluationRecord(
                candidate_id="cand-g1",
                run_id="run-eval-01-g1",
                evaluated_patch_sha256="1" * 64,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=None,
                minimality_score=None,
                root_cause_score=None,
                independent_verdict="PASS",
                evaluator_log_path="audit/g1.log",
                evaluated_at=utc_now_iso(),
            ),
            IndependentEvaluationRecord(
                candidate_id="cand-g2-1",
                run_id="run-eval-01-g2",
                evaluated_patch_sha256="1" * 64,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=3,
                minimality_score=2,
                root_cause_score=2,
                independent_verdict="PASS",
                evaluator_log_path="audit/g2-1.log",
                evaluated_at=utc_now_iso(),
            ),
            IndependentEvaluationRecord(
                candidate_id="cand-g2-2",
                run_id="run-eval-02-g2",
                evaluated_patch_sha256="1" * 64,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=None,
                minimality_score=None,
                root_cause_score=None,
                independent_verdict="PASS",
                evaluator_log_path="audit/g2-2.log",
                evaluated_at=utc_now_iso(),
            ),
        ]
        stub_db = _InMemoryReportDB(
            tasks=[task1, task2],
            runs=[run_g1_zero, run_g2_null, run_g2_obs],
            evaluations=evals,
        )

        report = compute_split_report(stub_db, "evaluation")  # type: ignore[arg-type]
        g1 = report["arms"][Arm.G1_SINGLE_NO_CLOUD.value]
        g2 = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]

        # G4: Observed 0 stays 0 with coverage=1.0
        g1_tu = g1["resources"]["token_usage"]
        self.assertEqual(g1["resources"]["local_prompt_tokens_total"], 0)
        self.assertEqual(g1_tu["local_prompt_tokens"]["observed_count"], 1)
        self.assertEqual(g1_tu["local_prompt_tokens"]["missing_count"], 0)
        self.assertEqual(g1_tu["local_prompt_tokens"]["coverage"], 1.0)
        # G1 rubric is all missing -> weighted_value_total is None, NOT 0
        self.assertIsNone(g1["weighted_value_total"])
        self.assertEqual(g1["weighted_value_denominator"], 1)
        self.assertEqual(g1["weighted_value_missing_count"], 1)

        # G4: All-missing cloud tokens remain None (JSON null), NOT 0
        g2_tu = g2["resources"]["token_usage"]
        self.assertIsNone(g2["resources"]["cloud_prompt_tokens_total"])
        self.assertIsNone(g2_tu["cloud_prompt_tokens"]["total"])
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["missing_count"], 2)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["coverage"], 0.0)
        # Mixed local tokens (None + 1000): mean is 1000.0 (not 500.0), coverage is 0.5
        self.assertEqual(g2_tu["local_prompt_tokens"]["total"], 1000)
        self.assertEqual(g2_tu["local_prompt_tokens"]["mean"], 1000.0)
        self.assertEqual(g2_tu["local_prompt_tokens"]["observed_count"], 1)
        self.assertEqual(g2_tu["local_prompt_tokens"]["missing_count"], 1)
        self.assertEqual(g2_tu["local_prompt_tokens"]["coverage"], 0.5)
        # Weighted Value denominator and missing count
        self.assertEqual(g2["weighted_value_total"], 3 * (3 + 2 + 2))
        self.assertEqual(g2["weighted_value_scored_count"], 1)
        self.assertEqual(g2["weighted_value_denominator"], 2)
        self.assertEqual(g2["weighted_value_missing_count"], 1)

        # Verify JSON serialization preserves NULL as JSON null
        serialized = json.loads(json.dumps(report))
        self.assertIsNone(
            serialized["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]["resources"][
                "cloud_prompt_tokens_total"
            ]
        )

        # G5: Slot-seconds (スロット秒) naming and note alongside wall/tokens/cloud-wait
        self.assertEqual(g1["resources"]["slot_request_sec_total"], 32.5)
        self.assertIn("スロット秒", g1["resources"]["slot_request_sec_note"])
        md = render_markdown_report(report)
        self.assertIn("Slot-Seconds (スロット秒)", md)
        self.assertIn("Wall Time (s)", md)
        self.assertIn("Cloud Wait (s)", md)
        self.assertIn("Local Tokens (P/C)", md)
        self.assertIn("NULL", md)

    # --- G6: Freeze manifest hash changes when prompt, rubric, or gate profile changes ---
    def test_g6_freeze_manifest_hash_changes_on_prompt_rubric_or_gate_profile_change(
        self,
    ) -> None:
        freeze_yaml = REPO_ROOT / "config" / "experiment_freeze.yaml"
        protected_file = REPO_ROOT / "config" / "protected_paths.txt"
        node_paths_file = REPO_ROOT / "config" / "node_paths.yaml"

        spec_file = self.base / "EVAL-01_spec.md"
        spec_file.write_text("# Spec v1\n", encoding="utf-8")
        gate_profile = self.base / "EVAL-01_ci.yaml"
        gate_profile.write_text("steps:\n  - name: build\n    command: dotnet build\n", encoding="utf-8")
        prompt_file = self.base / "gen_prompt.txt"
        prompt_file.write_text("Generate minimal C# fix v1.\n", encoding="utf-8")
        rubric_file = self.base / "rubric.yaml"
        rubric_file.write_text("version: r1\nmax_score: 3\n", encoding="utf-8")
        snap_file = self.base / "EVAL-01.tar"
        snap_file.write_bytes(b"snapshot-bytes-v1")

        planned_runs = [
            {"run_id": "run-eval-01-g1", "task_id": "EVAL-01", "arm": Arm.G1_SINGLE_NO_CLOUD.value},
            {"run_id": "run-eval-01-g2", "task_id": "EVAL-01", "arm": Arm.G2_SINGLE_WITH_CLOUD.value},
        ]

        def _compute(
            *,
            extra_rules: dict[str, Any] | None = None,
        ) -> tuple[dict[str, Any], str]:
            manifest = build_freeze_manifest(
                freeze_yaml,
                protected_file,
                node_paths_file=node_paths_file,
                snapshot_refs={"EVAL-01": snap_file},
                spec_paths={"EVAL-01": spec_file},
                gate_profile_paths={"EVAL-01": gate_profile},
                prompt_template_paths=[prompt_file],
                rubric_paths=[rubric_file],
                planned_runs=planned_runs,
                decision_rules=extra_rules,
            )
            return manifest, compute_freeze_manifest_sha256(manifest)

        base_manifest, base_sha = _compute()
        self.assertEqual(base_manifest["manifest_version"], FREEZE_MANIFEST_VERSION)
        self.assertEqual(len(base_sha), 64)
        self.assertEqual(len(base_manifest["planned_runs"]), 2)
        self.assertIn("decision_rules", base_manifest)
        self.assertIsNotNone(base_manifest["node_and_model_config"])

        # Deterministic match via compute_experiment_freeze_sha256
        same_sha = compute_experiment_freeze_sha256(
            freeze_yaml,
            protected_file,
            [prompt_file],
            node_paths_file=node_paths_file,
            snapshot_refs={"EVAL-01": snap_file},
            spec_paths={"EVAL-01": spec_file},
            gate_profile_paths={"EVAL-01": gate_profile},
            rubric_paths=[rubric_file],
            planned_runs=planned_runs,
        )
        self.assertEqual(same_sha, base_sha)

        # 1. Changing prompt changes freeze manifest hash
        prompt_file.write_text("Generate minimal C# fix v2.\n", encoding="utf-8")
        _, prompt_changed_sha = _compute()
        self.assertNotEqual(prompt_changed_sha, base_sha)
        prompt_file.write_text("Generate minimal C# fix v1.\n", encoding="utf-8")

        # 2. Changing rubric changes freeze manifest hash
        rubric_file.write_text("version: r2\nmax_score: 5\n", encoding="utf-8")
        _, rubric_changed_sha = _compute()
        self.assertNotEqual(rubric_changed_sha, base_sha)
        rubric_file.write_text("version: r1\nmax_score: 3\n", encoding="utf-8")

        # 3. Changing gate profile changes freeze manifest hash
        gate_profile.write_text("steps:\n  - name: test\n    command: dotnet test\n", encoding="utf-8")
        _, gate_changed_sha = _compute()
        self.assertNotEqual(gate_changed_sha, base_sha)
        gate_profile.write_text("steps:\n  - name: build\n    command: dotnet build\n", encoding="utf-8")

        # 4. Changing decision rules changes freeze manifest hash
        _, rules_changed_sha = _compute(extra_rules={"custom_threshold": 0.9})
        self.assertNotEqual(rules_changed_sha, base_sha)

    # --- G7: Scheduler rejects reusing or resuming an existing run_id with mismatched freeze hash ---
    def test_g7_scheduler_rejects_resuming_or_reusing_run_with_mismatched_freeze_hash(
        self,
    ) -> None:
        self._seed_eval_task("EVAL-01")
        freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")
        sm = _RecordingStateMachine(self.db)

        hash_v1 = "1" * 64
        hash_v2 = "2" * 64

        sched_v1 = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=freeze_cfg,
            freeze_sha256=hash_v1,
            state_machine=sm,  # type: ignore[arg-type]
        )
        run_ids = sched_v1.enqueue_matrix(["EVAL-01"], arms=[Arm.G1_SINGLE_NO_CLOUD])
        self.assertEqual(run_ids, ["run-eval-01-g1"])

        # Same hash reuse is allowed idempotently
        self.assertEqual(
            sched_v1.enqueue_matrix(["EVAL-01"], arms=[Arm.G1_SINGLE_NO_CLOUD]),
            ["run-eval-01-g1"],
        )

        # Different freeze hash reusing existing run_id via enqueue_matrix -> fail-closed!
        sched_v2 = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=freeze_cfg,
            freeze_sha256=hash_v2,
            state_machine=sm,  # type: ignore[arg-type]
        )
        with self.assertRaises(FreezeManifestMismatchError) as ctx_enq:
            sched_v2.enqueue_matrix(["EVAL-01"], arms=[Arm.G1_SINGLE_NO_CLOUD])
        self.assertEqual(ctx_enq.exception.run_id, "run-eval-01-g1")
        self.assertEqual(ctx_enq.exception.recorded_freeze_sha256, hash_v1)
        self.assertEqual(ctx_enq.exception.current_freeze_sha256, hash_v2)

        # Different freeze hash resuming QUEUED run via run_all_queued -> fail-closed!
        with self.assertRaises(FreezeManifestMismatchError):
            sched_v2.run_all_queued()
        self.assertEqual(sm.executed_run_ids, [])

        # Simulate interrupted active run (GENERATING) with hash_v1 -> sched_v2 must reject before mutating state!
        self.sync.commit_state_transition(
            "run-eval-01-g1",
            new_state=RunState.GENERATING.value,
            audit_event={"event": "enter_generating", "run_id": "run-eval-01-g1"},
        )
        with self.assertRaises(FreezeManifestMismatchError):
            sched_v2.run_all_queued()
        self.assertEqual(self.db.get_run("run-eval-01-g1").state, RunState.GENERATING.value)
        self.assertEqual(sm.executed_run_ids, [])

        # Matching freeze hash resumes cleanly
        completed = sched_v1.run_all_queued()
        self.assertEqual([r.run_id for r in completed], ["run-eval-01-g1"])
        self.assertEqual(sm.executed_run_ids, ["run-eval-01-g1"])

    # --- Normal case: All 6 planned runs completed and evaluated across arms ---
    def test_normal_case_all_six_runs_completed_and_evaluated(self) -> None:
        for i in range(1, 7):
            self._seed_eval_task(f"EVAL-0{i}", difficulty="M", weight=3)
            for arm in Arm:
                short = arm.value.split("_")[0].lower()
                run_id = f"run-eval-0{i}-{short}"
                cand_id = f"cand-{run_id}"
                self.db.create_run(
                    RunRecord(
                        run_id=run_id,
                        experiment_freeze_sha256=self.freeze_hash,
                        task_id=f"EVAL-0{i}",
                        arm=arm.value,
                        state=RunState.EVALUATED.value,
                        agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                        selected_candidate_id=cand_id,
                        wall_time_sec=100.0,
                        gpu_occupancy_sec=50.0,
                        cloud_wait_sec=20.0 if arm.uses_cloud else 0.0,
                        local_prompt_tokens=1000,
                        local_completion_tokens=200,
                        cloud_prompt_tokens=400 if arm.uses_cloud else 0,
                        cloud_completion_tokens=100 if arm.uses_cloud else 0,
                        retry_count=0,
                    )
                )
                self._seed_candidate(cand_id, run_id)
                self._seed_eval(cand_id, run_id, "PASS", scores=(3, 3, 3))

        report = compute_split_report(self.db, "evaluation")
        self.assertEqual(report["task_count"], 6)
        self.assertEqual(report["run_count"], 24)
        self.assertEqual(report["planned_runs_per_arm"], 6)
        self.assertEqual(report["excluded_runs"]["freeze_hash_mismatch"], [])
        self.assertEqual(report["excluded_runs"]["incomplete"], [])
        self.assertEqual(report["operational_failure_runs"], [])

        for arm in Arm:
            a = report["arms"][arm.value]
            self.assertEqual(a["planned_runs"], 6)
            self.assertEqual(a["completed_runs"], 6)
            self.assertEqual(a["missing_run_count"], 0)
            self.assertEqual(a["completion_rate"], 1.0)
            self.assertEqual(a["independent_pass_count"], 6)
            self.assertEqual(a["independent_pass_rate"], 1.0)
            self.assertEqual(a["false_acceptance_count"], 0)
            self.assertEqual(a["false_acceptance_rate"], 0.0)
            self.assertEqual(a["accepted_evaluation_coverage"], 1.0)
            self.assertEqual(a["weighted_value_total"], 6 * 3 * 9)
            self.assertEqual(a["weighted_value_scored_count"], 6)
            self.assertEqual(a["weighted_value_missing_count"], 0)
            self.assertEqual(a["resources"]["slot_request_sec_total"], 300.0)
            self.assertEqual(a["resources"]["local_prompt_tokens_total"], 6000)

        md = render_markdown_report(report)
        self.assertIn("100.0% (6/6)", md)
        self.assertIn("Slot-Seconds (スロット秒)", md)


if __name__ == "__main__":
    unittest.main()
