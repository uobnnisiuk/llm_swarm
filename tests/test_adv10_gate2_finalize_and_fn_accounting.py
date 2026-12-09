"""SWARM-ADV-10 tests: terminal candidate disposition on finalize and unified G2/G4 FN accounting."""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    InMemoryMockTransport,
    RemoteComment,
)
from orchestrator.config import load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.evaluator import IndependentEvaluator
from orchestrator.execution_backend import CommandResult, LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Result, Gate1Runner
from orchestrator.idempotency import TransientExternalError, compute_idem_key
from orchestrator.llm_client import GenerationRequest, GenerationResponse, MockLLMClient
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
from orchestrator.scheduler import ExperimentScheduler, reconcile_on_startup
from orchestrator.state_machine import (
    RunExecutionHooks,
    RunStateMachine,
    WallClockTimeoutError,
)
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.report_generator import compute_split_report, render_markdown_report
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


class _FailingListCommentsTransport(InMemoryMockTransport):
    """Mock transport whose list_comments raises TransientExternalError after review request."""

    def list_comments(self, pr_id: str) -> list[RemoteComment]:
        raise TransientExternalError("Simulated GitHub API outage while polling Gate 2")


class _SecondSlotOOMBackend(LocalSubprocessBackend):
    """Passes the first Gate 1 command (slot 1) and simulates OOMKill on the second (slot 2)."""

    def __init__(self) -> None:
        super().__init__()
        self._calls = 0

    def run_command(self, **kwargs):  # type: ignore[override]
        self._calls += 1
        if self._calls == 2:
            return CommandResult(
                exit_code=137,
                stdout="",
                stderr="Simulated cgroup OOMKill on slot 2",
                duration_sec=0.05,
                peak_rss_mib=6144.0,
                oom_killed=True,
                command_rendered=str(kwargs.get("command", "")),
                memory_measurement_status="measured",
                oom_kill_count=1,
                termination_category="oom_killed",
            )
        return super().run_command(**kwargs)


def _make_base_snapshot(base_dir: Path, task_id: str) -> tuple[Path, Path, Path, Path]:
    src_repo = base_dir / "src_repo"
    src_repo.mkdir(parents=True)
    (src_repo / "src").mkdir()
    (src_repo / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")
    (src_repo / "tests").mkdir()
    (src_repo / "tests" / "BasicTests.cs").write_text("ok\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(src_repo), "init", "-b", "main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(src_repo), "config", "user.name", "t"], check=True)
    subprocess.run(
        ["git", "-C", str(src_repo), "config", "user.email", "t@localhost"], check=True
    )
    subprocess.run(["git", "-C", str(src_repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(src_repo), "commit", "-m", "base"],
        check=True,
        capture_output=True,
    )

    snaps = base_dir / "snapshots"
    build_stripped_tarball(src_repo, "HEAD", snaps / f"{task_id}.tar")

    spec_path = base_dir / f"{task_id}_spec.md"
    spec_path.write_text("Fix Solver.cs so it contains FIXED.\n", encoding="utf-8")

    profile_path = base_dir / f"{task_id}_ci.yaml"
    profile_path.write_text(
        yaml.safe_dump(
            {
                "task_id": task_id,
                "environment": {},
                "container_options": {"network": "none", "memory_limit_gib": 6.0},
                "steps": [
                    {"name": "Mock build & test", "command": "grep -q FIXED src/Solver.cs"},
                ],
            }
        ),
        encoding="utf-8",
    )

    hidden_dir = base_dir / "hidden_assets" / task_id
    (hidden_dir / "overlay" / "tests").mkdir(parents=True)
    (hidden_dir / "overlay" / "tests" / "hidden_check.sh").write_text(
        "#!/usr/bin/env bash\ngrep -q FIXED src/Solver.cs\n",
        encoding="utf-8",
    )
    (hidden_dir / "eval_config.yaml").write_text(
        yaml.safe_dump({"hidden_test_command": "bash tests/hidden_check.sh"}),
        encoding="utf-8",
    )
    return snaps, spec_path, profile_path, hidden_dir


def _make_approve_comment(
    run_id: str, cand: CandidateRecord, *, comment_id: str
) -> RemoteComment:
    req_id = compute_idem_key(
        run_id,
        "POST_REVIEW_REQUEST",
        f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
    )
    body = (
        "```yaml\n"
        'schema_version: "v1"\n'
        f'review_request_id: "{req_id}"\n'
        f'target_candidate_id: "{cand.candidate_id}"\n'
        f'target_patch_sha256: "{cand.patch_sha256}"\n'
        'reviewer_model_id: "gemini-task-agent"\n'
        'decision: "APPROVE"\n'
        'confidence: "high"\n'
        "findings: []\n"
        "unresolved_questions: []\n"
        "token_usage:\n"
        "  prompt_tokens: 300\n"
        "  completion_tokens: 80\n"
        "```\n"
    )
    return RemoteComment(
        comment_id=comment_id,
        author="gemini-task-agent",
        body=body,
        created_at=utc_now_iso(),
    )


class TestAdv10Gate2FinalizeAndFnAccounting(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.snaps, self.spec_path, self.profile_path, self.hidden_dir = (
            _make_base_snapshot(self.base, "EVAL-10")
        )
        self.db.upsert_task(
            TaskRecord(
                task_id="EVAL-10",
                split="evaluation",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.hidden_dir),
            )
        )
        self.freeze_cfg = load_experiment_freeze(
            REPO_ROOT / "config" / "experiment_freeze.yaml"
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _default_llm(self) -> MockLLMClient:
        def _handler(req: GenerationRequest) -> GenerationResponse:
            if req.worker_slot == "qwen4-slot-2":
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n// sibling\n"},
                    prompt_tokens=200,
                    completion_tokens=40,
                    gpu_occupancy_sec=0.5,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=150,
                completion_tokens=30,
                gpu_occupancy_sec=0.4,
            )

        return MockLLMClient(_handler)

    def test_gate2_blocked_external_normal_path_finalizes_pending_candidate(self) -> None:
        """Completion condition 1 (normal path): Gate 2 BLOCKED_EXTERNAL leaves no PENDING_GATE2."""
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_normal",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=lambda *_args: []),
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="1" * 64,
            state_machine=sm,
        )
        run_id = sched.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="adv10norm"
        )[0]
        res = sched.run_all_queued()[0]

        self.assertEqual(res.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(res.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        cands = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].disposition, CandidateDisposition.ABORTED_OPERATIONAL.value)
        self.assertNotEqual(cands[0].disposition, CandidateDisposition.PENDING_GATE2.value)
        self.assertNotEqual(cands[0].disposition, CandidateDisposition.REJECTED_BY_GATE2.value)
        self.assertEqual(cands[0].gate2_decision, Gate2Decision.ERROR.value)
        self.assertIn("BLOCKED_EXTERNAL", cands[0].rejection_reason or "")

    def test_gate2_blocked_external_resume_path_finalizes_pending_candidate(self) -> None:
        """Completion condition 1 (resume path): resumed Gate 2 BLOCKED_EXTERNAL leaves no PENDING_GATE2."""
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)

        def _crash_hook(_run_id: str, _pr_id: str, _cand: CandidateRecord) -> list[RemoteComment]:
            raise RuntimeError("Simulated crash before Gate 2 completes")

        sm_crash = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_resume_crash",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_crash_hook),
        )
        sched_crash = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="2" * 64,
            state_machine=sm_crash,
        )
        run_id = sched_crash.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="adv10res"
        )[0]
        with self.assertRaisesRegex(RuntimeError, "Simulated crash"):
            sm_crash.execute_run(run_id)

        # Invariant check: before completion, crash leaves PENDING_GATE2 intact for resume.
        mid_run = self.db.get_run(run_id)
        assert mid_run is not None
        self.assertEqual(mid_run.state, RunState.GATE2_REVIEWING.value)
        mid_cands = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(mid_cands), 1)
        self.assertEqual(mid_cands[0].disposition, CandidateDisposition.PENDING_GATE2.value)

        # Startup reconcile must reconnect without prematurely finalizing PENDING_GATE2.
        rec = reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client)
        self.assertEqual(len(rec.reconnected_gate2_runs), 1)
        self.assertEqual(
            self.db.list_candidates_for_run(run_id)[0].disposition,
            CandidateDisposition.PENDING_GATE2.value,
        )

        # Resume and finish with BLOCKED_EXTERNAL -> must finalize candidate to ABORTED_OPERATIONAL.
        sm_resume = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_resume_finish",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=lambda *_args: []),
        )
        res = sm_resume.execute_run(run_id)
        self.assertEqual(res.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(res.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        final_cands = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(final_cands), 1)
        self.assertEqual(
            final_cands[0].disposition, CandidateDisposition.ABORTED_OPERATIONAL.value
        )
        self.assertEqual(final_cands[0].gate2_decision, Gate2Decision.ERROR.value)

    def test_timeout_external_error_and_g4_slot2_oom_finalize_all_pending_candidates(self) -> None:
        """All _finalize operational-failure paths (TIMEOUT, exception BLOCKED_EXTERNAL, G4 slot2 OOM) leave zero PENDING_GATE2."""
        # 1. WallClockTimeoutError during GATE2_REVIEWING
        transport_to = InMemoryMockTransport()
        sm_to = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_to",
            snapshots_dir=self.snaps,
            cloud_client=CloudReviewClient(self.db, transport_to, self.sync.ledger_repo_dir),
            hooks=RunExecutionHooks(
                on_review_requested=lambda *_a: (_ for _ in ()).throw(
                    WallClockTimeoutError("Simulated wall-clock timeout")
                )
            ),
        )
        sched_to = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="3" * 64,
            state_machine=sm_to,
        )
        run_to = sched_to.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="adv10to"
        )[0]
        res_to = sm_to.execute_run(run_to)
        self.assertEqual(res_to.agent_verdict, AgentVerdict.TIMEOUT.value)
        self.assertEqual(
            [c.disposition for c in self.db.list_candidates_for_run(run_to)],
            [CandidateDisposition.ABORTED_OPERATIONAL.value],
        )

        # 2. TransientExternalError exception path during GATE2_REVIEWING
        transport_err = _FailingListCommentsTransport()
        sm_err = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_ext_err",
            snapshots_dir=self.snaps,
            cloud_client=CloudReviewClient(self.db, transport_err, self.sync.ledger_repo_dir),
        )
        sched_err = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="3" * 64,
            state_machine=sm_err,
        )
        run_err = sched_err.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="adv10err"
        )[0]
        res_err = sm_err.execute_run(run_err)
        self.assertEqual(res_err.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        self.assertEqual(
            [c.disposition for c in self.db.list_candidates_for_run(run_err)],
            [CandidateDisposition.ABORTED_OPERATIONAL.value],
        )

        # 3. G4 slot 1 passes Gate 1 (inserted as PENDING_GATE2) and slot 2 hits OOMKill
        sm_oom = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(_SecondSlotOOMBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_g4_oom",
            snapshots_dir=self.snaps,
            cloud_client=CloudReviewClient(
                self.db, InMemoryMockTransport(), self.sync.ledger_repo_dir
            ),
        )
        sched_oom = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="3" * 64,
            state_machine=sm_oom,
        )
        run_oom = sched_oom.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G4_MULTI_WITH_CLOUD], run_prefix="adv10oom"
        )[0]
        res_oom = sm_oom.execute_run(run_oom)
        self.assertEqual(res_oom.agent_verdict, AgentVerdict.RESOURCE_ABORTED.value)
        oom_cands = self.db.list_candidates_for_run(run_oom)
        self.assertEqual(len(oom_cands), 1)
        self.assertEqual(
            oom_cands[0].disposition, CandidateDisposition.ABORTED_OPERATIONAL.value
        )

    def test_fn_accounting_unified_across_g2_and_g4_for_operational_failures(self) -> None:
        """Completion condition 2: disposition-based FN rule is uniform across G2/G4 with additive op-failure accounting."""
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_fn",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=lambda *_args: []),
        )
        freeze_sha = "4" * 64
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=freeze_sha,
            state_machine=sm,
        )
        run_ids = sched.enqueue_matrix(
            ["EVAL-10"],
            arms=[Arm.G2_SINGLE_WITH_CLOUD, Arm.G4_MULTI_WITH_CLOUD],
            run_prefix="adv10fn",
        )
        completed = sched.run_all_queued()
        self.assertEqual(len(completed), 2)

        by_arm = {r.arm: r for r in completed}
        g2_cands = self.db.list_candidates_for_run(by_arm[Arm.G2_SINGLE_WITH_CLOUD.value].run_id)
        g4_cands = self.db.list_candidates_for_run(by_arm[Arm.G4_MULTI_WITH_CLOUD.value].run_id)
        self.assertEqual(
            [c.disposition for c in g2_cands],
            [CandidateDisposition.ABORTED_OPERATIONAL.value],
        )
        self.assertEqual(
            sorted(c.disposition for c in g4_cands),
            sorted(
                [
                    CandidateDisposition.ABORTED_OPERATIONAL.value,
                    CandidateDisposition.DISCARDED_BY_SELECTOR.value,
                ]
            ),
        )

        # Evaluate both runs independently (G4's DISCARDED_BY_SELECTOR sibling passes hidden tests).
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        for rid in run_ids:
            evaluator.evaluate_run(rid)

        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)
        g2_rep = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]
        g4_rep = report["arms"][Arm.G4_MULTI_WITH_CLOUD.value]

        # Unified disposition-based rule (SR-19) + run-level Option (a) (SR-23):
        # - ABORTED_OPERATIONAL is excluded from quality FN in both G2 and G4.
        # - Candidate-level quality dispositions (DISCARDED_BY_SELECTOR, REJECTED_BY_GATE2)
        #   remain counted in quality FN regardless of run verdict (CG-06 invariant).
        # - Run-level primary lost_solution_run_rate excludes operational-failure runs from both
        #   numerator and denominator (denominator 0 -> None).
        # G2 has only 1 ABORTED_OPERATIONAL candidate -> quality FN = 0; run-level primary = 0/0 (None).
        self.assertEqual(g2_rep["operational_failure_count"], 1)
        self.assertEqual(g2_rep["rejected_gate1_passed_candidates"], 0)
        self.assertEqual(g2_rep["evaluated_eligible_rejected_count"], 0)
        self.assertEqual(g2_rep["fn_candidate_count"], 0)
        self.assertEqual(g2_rep["excessive_rejection_candidate_count"], 0)
        self.assertIsNone(g2_rep["excessive_rejection_rate_candidate"])
        self.assertEqual(g2_rep["lost_solution_run_count"], 0)
        self.assertEqual(g2_rep["fn_run_count"], 0)
        self.assertEqual(g2_rep["lost_solution_run_denominator"], 0)
        self.assertIsNone(g2_rep["lost_solution_run_rate"])
        self.assertIsNone(g2_rep["fnr_run"])
        self.assertEqual(g2_rep["operational_failure_aborted_candidate_count"], 1)

        # G4 has 1 ABORTED_OPERATIONAL (excluded from quality FN) + 1 DISCARDED_BY_SELECTOR
        # (counted in candidate-level quality FN as PASS) -> rejected_gate1_passed_candidates == 1.
        # Under SR-23 Option (a), the operational-failure run is excluded from run-level primary
        # numerator and denominator -> 0/0 (None), matching G2.
        self.assertEqual(g4_rep["operational_failure_count"], 1)
        self.assertEqual(g4_rep["rejected_gate1_passed_candidates"], 1)
        self.assertEqual(g4_rep["evaluated_eligible_rejected_count"], 1)
        self.assertEqual(g4_rep["fn_candidate_count"], 1)
        self.assertEqual(g4_rep["excessive_rejection_candidate_count"], 1)
        self.assertEqual(g4_rep["excessive_rejection_rate_candidate"], 1.0)
        self.assertEqual(g4_rep["lost_solution_run_count"], 0)
        self.assertEqual(g4_rep["fn_run_count"], 0)
        self.assertEqual(g4_rep["lost_solution_run_denominator"], 0)
        self.assertIsNone(g4_rep["lost_solution_run_rate"])
        self.assertIsNone(g4_rep["fnr_run"])
        self.assertEqual(g4_rep["operational_failure_aborted_candidate_count"], 1)

        # Additive independent operational-failure accounting does not alter quality FN counts.
        self.assertEqual(g2_rep["operational_failure_candidate_count"], 1)
        self.assertEqual(g2_rep["operational_failure_evaluated_pass_candidate_count"], 0)
        self.assertEqual(g2_rep["operational_failure_lost_solution_run_count"], 0)

        self.assertEqual(g4_rep["operational_failure_candidate_count"], 2)
        self.assertEqual(g4_rep["operational_failure_evaluated_pass_candidate_count"], 1)
        self.assertEqual(g4_rep["operational_failure_lost_solution_run_count"], 1)

        md = render_markdown_report(report)
        self.assertIn("Op-Failure Candidates (Aborted / G1-Pass)", md)

    def test_crash_before_finalize_preserves_pending_gate2_and_resumes_to_approve(self) -> None:
        """Completion condition 3: mid-run crash keeps PENDING_GATE2 and resumes cleanly to CLAIMED_VERIFIED."""
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)

        def _crash_hook(_run_id: str, _pr_id: str, _cand: CandidateRecord) -> list[RemoteComment]:
            raise RuntimeError("Simulated crash before finalize")

        sm_crash = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_crash_ok",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_crash_hook),
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="5" * 64,
            state_machine=sm_crash,
        )
        run_id = sched.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="adv10ok"
        )[0]
        with self.assertRaisesRegex(RuntimeError, "Simulated crash"):
            sm_crash.execute_run(run_id)

        rec = reconcile_on_startup(self.db, self.sync, cloud_client=cloud_client)
        self.assertEqual(len(rec.reconnected_gate2_runs), 1)
        self.assertEqual(
            self.db.list_candidates_for_run(run_id)[0].disposition,
            CandidateDisposition.PENDING_GATE2.value,
        )

        sm_resume = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_crash_resume",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(
                on_review_requested=lambda rid, _pid, c: [
                    _make_approve_comment(rid, c, comment_id="rev-approve-after-resume")
                ]
            ),
        )
        res = sm_resume.execute_run(run_id)
        self.assertEqual(res.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        final_cands = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(final_cands), 1)
        self.assertEqual(final_cands[0].disposition, CandidateDisposition.SELECTED_FINAL.value)
        self.assertEqual(final_cands[0].gate2_decision, Gate2Decision.APPROVED.value)

    def test_g3_and_g4_slot2_timeout_normalize_slot1_and_match_operational_accounting(
        self,
    ) -> None:
        """SWARM-ADV-10 derivative (SR-22): G3 and G4 normalize unselected slot 1 to ABORTED_OPERATIONAL on slot 2 timeout."""

        class _Slot1PassSlot2TimeoutGate1Runner:
            def __init__(self) -> None:
                self.protected_paths_file = PROTECTED_FILE
                self._calls = 0

            def run(
                self,
                workdir: Path,
                profile_path: Path,
                *,
                step_timeout_sec: float | None = None,
                run_deadline_monotonic: float | None = None,
                base_sha: str | None = None,
                patch_text: str | None = None,
            ) -> Gate1Result:
                self._calls += 1
                if self._calls == 1:
                    patch_sha = hashlib.sha256((patch_text or "").encode("utf-8")).hexdigest()
                    return Gate1Result(
                        passed=True,
                        exit_code=0,
                        duration_sec=0.1,
                        peak_rss_mib=32.0,
                        patch_sha256=patch_sha,
                    )
                return Gate1Result(
                    passed=False,
                    exit_code=124,
                    duration_sec=0.1,
                    peak_rss_mib=None,
                    timed_out=True,
                    failed_step="Mock build & test",
                    error_summary="Gate 1 step timed out on slot 2",
                )

        freeze_sha = "6" * 64
        sm_g3 = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=_Slot1PassSlot2TimeoutGate1Runner(),  # type: ignore[arg-type]
            workdirs_root=self.base / "workdirs_g3_slot2_timeout",
            snapshots_dir=self.snaps,
        )
        sched_g3 = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=freeze_sha,
            state_machine=sm_g3,
        )
        run_g3 = sched_g3.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G3_MULTI_NO_CLOUD], run_prefix="adv10deriv"
        )[0]
        res_g3 = sm_g3.execute_run(run_g3)

        sm_g4 = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=_Slot1PassSlot2TimeoutGate1Runner(),  # type: ignore[arg-type]
            workdirs_root=self.base / "workdirs_g4_slot2_timeout",
            snapshots_dir=self.snaps,
            cloud_client=CloudReviewClient(
                self.db, InMemoryMockTransport(), self.sync.ledger_repo_dir
            ),
        )
        sched_g4 = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=freeze_sha,
            state_machine=sm_g4,
        )
        run_g4 = sched_g4.enqueue_matrix(
            ["EVAL-10"], arms=[Arm.G4_MULTI_WITH_CLOUD], run_prefix="adv10deriv"
        )[0]
        res_g4 = sm_g4.execute_run(run_g4)

        self.assertEqual(res_g3.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(res_g4.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(res_g3.agent_verdict, AgentVerdict.TIMEOUT.value)
        self.assertEqual(res_g4.agent_verdict, AgentVerdict.TIMEOUT.value)
        self.assertIsNone(res_g3.selected_candidate_id)
        self.assertIsNone(res_g4.selected_candidate_id)

        g3_cands = self.db.list_candidates_for_run(run_g3)
        g4_cands = self.db.list_candidates_for_run(run_g4)
        self.assertEqual(len(g3_cands), 1)
        self.assertEqual(len(g4_cands), 1)
        self.assertEqual(
            g3_cands[0].disposition, CandidateDisposition.ABORTED_OPERATIONAL.value
        )
        self.assertEqual(
            g4_cands[0].disposition, CandidateDisposition.ABORTED_OPERATIONAL.value
        )
        self.assertEqual(g3_cands[0].gate2_decision, Gate2Decision.NOT_APPLICABLE.value)
        self.assertEqual(g4_cands[0].gate2_decision, Gate2Decision.ERROR.value)

        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        self.assertEqual(evaluator.evaluate_run(run_g3), [])
        self.assertEqual(evaluator.evaluate_run(run_g4), [])
        self.assertIsNone(self.db.get_independent_evaluation(g3_cands[0].candidate_id))
        self.assertIsNone(self.db.get_independent_evaluation(g4_cands[0].candidate_id))

        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)
        g3_rep = report["arms"][Arm.G3_MULTI_NO_CLOUD.value]
        g4_rep = report["arms"][Arm.G4_MULTI_WITH_CLOUD.value]

        for key in (
            "operational_failure_aborted_candidate_count",
            "operational_failure_evaluated_pass_candidate_count",
            "operational_failure_lost_solution_run_count",
        ):
            self.assertEqual(g3_rep[key], g4_rep[key])

        self.assertEqual(g3_rep["operational_failure_aborted_candidate_count"], 1)
        self.assertEqual(g3_rep["operational_failure_evaluated_pass_candidate_count"], 0)
        self.assertEqual(g3_rep["operational_failure_lost_solution_run_count"], 0)

    def test_run_level_option_a_auxiliary_metrics_and_markdown_on_g2_g4_counterexample(
        self,
    ) -> None:
        """SR-23 Option (a): auxiliary_metrics (including legacy all-completed sensitivity) and Markdown rendering."""
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=self._default_llm(),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_aux",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=lambda *_args: []),
        )
        freeze_sha = "7" * 64
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=freeze_sha,
            state_machine=sm,
        )
        run_ids = sched.enqueue_matrix(
            ["EVAL-10"],
            arms=[Arm.G2_SINGLE_WITH_CLOUD, Arm.G4_MULTI_WITH_CLOUD],
            run_prefix="adv10aux",
        )
        sched.run_all_queued()

        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        for rid in run_ids:
            evaluator.evaluate_run(rid)

        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)
        g2_rep = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]
        g4_rep = report["arms"][Arm.G4_MULTI_WITH_CLOUD.value]

        # Primary run-level metric matches across G2 and G4: denominator 0 -> None (not 0.0).
        for rep in (g2_rep, g4_rep):
            self.assertEqual(rep["lost_solution_run_count"], 0)
            self.assertEqual(rep["lost_solution_run_denominator"], 0)
            self.assertIsNone(rep["lost_solution_run_rate"])
            self.assertIsNone(rep["fnr_run"])

        # Auxiliary metrics for G2 (1 BLOCKED_EXTERNAL run, 1 ABORTED_OPERATIONAL G1-pass cand, unevaluated).
        g2_aux = g2_rep["auxiliary_metrics"]
        self.assertEqual(g2_aux["operational_failure_run_count"], 1)
        self.assertEqual(
            g2_aux["operational_failure_breakdown"][AgentVerdict.BLOCKED_EXTERNAL.value], 1
        )
        self.assertEqual(g2_aux["gate1_passed_candidate_count"], 1)
        self.assertEqual(g2_aux["evaluated_candidate_count"], 0)
        self.assertEqual(g2_aux["unevaluated_candidate_count"], 1)
        self.assertEqual(g2_aux["known_pass_candidate_count"], 0)
        self.assertEqual(g2_aux["independent_pass_rate_planned"], 0.0)
        self.assertEqual(g2_aux["independent_pass_rate_completed"], 0.0)
        self.assertEqual(g2_aux["operational_failure_rate_planned"], round(1 / 6, 4))
        self.assertEqual(g2_aux["operational_failure_rate_completed"], 1.0)
        self.assertEqual(g2_aux["lost_solution_run_count_all_completed"], 0)
        self.assertEqual(g2_aux["lost_solution_run_rate_all_completed"], 0.0)

        # Auxiliary metrics for G4 (1 BLOCKED_EXTERNAL run, 2 G1-pass cands: 1 evaluated PASS + 1 unevaluated).
        # Legacy all-completed sensitivity reproduces the pre-SR-23 value (1 / 1 = 1.0).
        g4_aux = g4_rep["auxiliary_metrics"]
        self.assertEqual(g4_aux["operational_failure_run_count"], 1)
        self.assertEqual(
            g4_aux["operational_failure_breakdown"][AgentVerdict.BLOCKED_EXTERNAL.value], 1
        )
        self.assertEqual(g4_aux["gate1_passed_candidate_count"], 2)
        self.assertEqual(g4_aux["evaluated_candidate_count"], 1)
        self.assertEqual(g4_aux["unevaluated_candidate_count"], 1)
        self.assertEqual(g4_aux["known_pass_candidate_count"], 1)
        self.assertEqual(g4_aux["independent_pass_rate_planned"], 0.0)
        self.assertEqual(g4_aux["independent_pass_rate_completed"], 0.0)
        self.assertEqual(g4_aux["operational_failure_rate_planned"], round(1 / 6, 4))
        self.assertEqual(g4_aux["operational_failure_rate_completed"], 1.0)
        self.assertEqual(g4_aux["lost_solution_run_count_all_completed"], 1)
        self.assertEqual(g4_aux["lost_solution_run_rate_all_completed"], 1.0)

        # Metric definitions record conditional primary semantics and auxiliary definitions.
        defs = report["metric_definitions"]
        self.assertIn("auxiliary_metrics", defs)
        self.assertIn("lost_solution_run_rate_all_completed", defs)
        self.assertIn("MUST NOT be claimed", defs["lost_solution_run_rate"])

        # Markdown renders primary denominator (0/0 -> N/A) and auxiliary metrics section with legacy values.
        md = render_markdown_report(report)
        self.assertIn("N/A (0/0)", md)
        self.assertIn("## Auxiliary Metrics", md)
        self.assertIn("Legacy All-Completed Lost-Solution Rate", md)
        self.assertIn("100.0% (1/1)", md)
        self.assertIn("0.0% (0/1)", md)
        self.assertIn("do NOT claim arm superiority", md)

    def test_run_level_option_a_exhausted_keeps_candidate_fn_and_excludes_from_primary_run_metric(
        self,
    ) -> None:
        """SR-23 Option (a) + CG-06: EXHAUSTED quality-rejected PASS counts in candidate FN and legacy base, excluded from primary run metric."""
        self.db.upsert_task(
            TaskRecord(
                task_id="EVAL-11",
                split="evaluation",
                snapshot_sha="b" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.hidden_dir),
            )
        )
        freeze_sha = "8" * 64

        # G2: 1 EXHAUSTED run (with REJECTED_BY_GATE2 PASS candidate) + 1 CLAIMED_VERIFIED PASS run.
        self.db.create_run(
            RunRecord(
                run_id="run-sr23-g2-exhausted",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-10",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.EXHAUSTED.value,
                selected_candidate_id=None,
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id="cand-sr23-g2-rej",
                run_id="run-sr23-g2-exhausted",
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path="patches/cand-sr23-g2-rej.patch",
                patch_sha256="a" * 64,
                gate1_passed=1,
                gate1_duration_sec=1.0,
                gate1_peak_rss_mib=64.0,
                gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
                disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
                rejection_reason="Gate 2 requested changes",
                created_at=utc_now_iso(),
            )
        )
        self.db.insert_independent_evaluation(
            IndependentEvaluationRecord(
                candidate_id="cand-sr23-g2-rej",
                run_id="run-sr23-g2-exhausted",
                evaluated_patch_sha256="a" * 64,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=None,
                minimality_score=None,
                root_cause_score=None,
                independent_verdict="PASS",
                evaluator_log_path="audit/eval_cand-sr23-g2-rej.log",
                evaluated_at=utc_now_iso(),
            )
        )

        self.db.create_run(
            RunRecord(
                run_id="run-sr23-g2-ok",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-11",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id="cand-sr23-g2-ok",
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id="cand-sr23-g2-ok",
                run_id="run-sr23-g2-ok",
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path="patches/cand-sr23-g2-ok.patch",
                patch_sha256="b" * 64,
                gate1_passed=1,
                gate1_duration_sec=1.0,
                gate1_peak_rss_mib=64.0,
                gate2_decision=Gate2Decision.APPROVED.value,
                disposition=CandidateDisposition.SELECTED_FINAL.value,
                rejection_reason=None,
                created_at=utc_now_iso(),
            )
        )
        self.db.insert_independent_evaluation(
            IndependentEvaluationRecord(
                candidate_id="cand-sr23-g2-ok",
                run_id="run-sr23-g2-ok",
                evaluated_patch_sha256="b" * 64,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=3,
                minimality_score=3,
                root_cause_score=3,
                independent_verdict="PASS",
                evaluator_log_path="audit/eval_cand-sr23-g2-ok.log",
                evaluated_at=utc_now_iso(),
            )
        )

        # G4: only 1 EXHAUSTED run with REJECTED_BY_GATE2 PASS -> denominator 0 -> primary None.
        self.db.create_run(
            RunRecord(
                run_id="run-sr23-g4-exhausted",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-10",
                arm=Arm.G4_MULTI_WITH_CLOUD.value,
                state=RunState.EVALUATED.value,
                agent_verdict=AgentVerdict.EXHAUSTED.value,
                selected_candidate_id=None,
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id="cand-sr23-g4-rej",
                run_id="run-sr23-g4-exhausted",
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path="patches/cand-sr23-g4-rej.patch",
                patch_sha256="c" * 64,
                gate1_passed=1,
                gate1_duration_sec=1.0,
                gate1_peak_rss_mib=64.0,
                gate2_decision=Gate2Decision.REQUEST_CHANGES.value,
                disposition=CandidateDisposition.REJECTED_BY_GATE2.value,
                rejection_reason="Gate 2 requested changes",
                created_at=utc_now_iso(),
            )
        )
        self.db.insert_independent_evaluation(
            IndependentEvaluationRecord(
                candidate_id="cand-sr23-g4-rej",
                run_id="run-sr23-g4-exhausted",
                evaluated_patch_sha256="c" * 64,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=None,
                minimality_score=None,
                root_cause_score=None,
                independent_verdict="PASS",
                evaluator_log_path="audit/eval_cand-sr23-g4-rej.log",
                evaluated_at=utc_now_iso(),
            )
        )

        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)
        g2 = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]
        g4 = report["arms"][Arm.G4_MULTI_WITH_CLOUD.value]

        # Candidate-level FN is unchanged (CG-06): REJECTED_BY_GATE2 PASS in EXHAUSTED run is counted.
        self.assertEqual(g2["fn_candidate_count"], 1)
        self.assertEqual(g2["excessive_rejection_rate_candidate"], 1.0)
        self.assertEqual(g4["fn_candidate_count"], 1)
        self.assertEqual(g4["excessive_rejection_rate_candidate"], 1.0)

        # G2 primary run-level metric excludes EXHAUSTED from numerator & denominator: 0 / (2 - 1) = 0.0.
        self.assertEqual(g2["completed_runs"], 2)
        self.assertEqual(g2["lost_solution_run_count"], 0)
        self.assertEqual(g2["lost_solution_run_denominator"], 1)
        self.assertEqual(g2["lost_solution_run_rate"], 0.0)
        self.assertEqual(g2["fnr_run"], 0.0)

        # G2 auxiliary metrics preserve EXHAUSTED in legacy all-completed sensitivity: 1 / 2 = 0.5.
        g2_aux = g2["auxiliary_metrics"]
        self.assertEqual(g2_aux["operational_failure_run_count"], 1)
        self.assertEqual(g2_aux["operational_failure_breakdown"][AgentVerdict.EXHAUSTED.value], 1)
        self.assertEqual(g2_aux["gate1_passed_candidate_count"], 2)
        self.assertEqual(g2_aux["evaluated_candidate_count"], 2)
        self.assertEqual(g2_aux["unevaluated_candidate_count"], 0)
        self.assertEqual(g2_aux["known_pass_candidate_count"], 2)
        self.assertEqual(g2_aux["independent_pass_rate_planned"], round(1 / 6, 4))
        self.assertEqual(g2_aux["independent_pass_rate_completed"], 0.5)
        self.assertEqual(g2_aux["operational_failure_rate_planned"], round(1 / 6, 4))
        self.assertEqual(g2_aux["operational_failure_rate_completed"], 0.5)
        self.assertEqual(g2_aux["lost_solution_run_count_all_completed"], 1)
        self.assertEqual(g2_aux["lost_solution_run_rate_all_completed"], 0.5)

        # G4 has denominator 0 -> primary rate is None (distinct from 0.0), legacy sensitivity is 1/1 = 1.0.
        self.assertEqual(g4["completed_runs"], 1)
        self.assertEqual(g4["lost_solution_run_count"], 0)
        self.assertEqual(g4["lost_solution_run_denominator"], 0)
        self.assertIsNone(g4["lost_solution_run_rate"])
        self.assertIsNone(g4["fnr_run"])
        self.assertEqual(g4["auxiliary_metrics"]["lost_solution_run_count_all_completed"], 1)
        self.assertEqual(g4["auxiliary_metrics"]["lost_solution_run_rate_all_completed"], 1.0)


if __name__ == "__main__":
    unittest.main()
