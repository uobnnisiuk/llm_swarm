"""CG-07 tests: S1 startup reconcile, S2 fault-injection resume boundaries, and S3 generational backups."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from orchestrator.backup_bundle import (
    BACKUP_BUNDLE_SCHEMA_VERSION,
    BACKUP_RECEIPT_SCHEMA_VERSION,
    BackupStatusCode,
    GenerationBackupManager,
    resolve_backup_config,
)
from orchestrator.cloud_review_client import (
    CloudReviewClient,
    InMemoryMockTransport,
    RemoteComment,
)
from orchestrator.config import (
    build_freeze_manifest,
    load_experiment_freeze,
    load_node_paths,
)
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.evaluator import EVAL_TEMP_PREFIX, IndependentEvaluator
from orchestrator.execution_backend import CommandResult, ExecutionBackend, LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.idempotency import compute_idem_key
from orchestrator.llm_client import GenerationRequest, GenerationResponse, MockLLMClient
from orchestrator.main import cli_main
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    ExternalOpStatus,
    Gate2Decision,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.scheduler import ExperimentScheduler, reconcile_on_startup
from orchestrator.state_machine import RunExecutionHooks, RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
FREEZE_YAML = REPO_ROOT / "config" / "experiment_freeze.yaml"
NODE_PATHS_YAML = REPO_ROOT / "config" / "node_paths.yaml"


DEFAULT_TEST_REVIEW_REQUEST_ID = "a" * 24


def _make_review_yaml(
    candidate_id: str,
    patch_sha: str,
    decision: str = "APPROVE",
    *,
    review_request_id: str = DEFAULT_TEST_REVIEW_REQUEST_ID,
) -> str:
    return (
        "```yaml\n"
        'schema_version: "v1"\n'
        f'target_candidate_id: "{candidate_id}"\n'
        f'target_patch_sha256: "{patch_sha}"\n'
        'reviewer_model_id: "gemini-task-agent"\n'
        f'review_request_id: "{review_request_id}"\n'
        f'decision: "{decision}"\n'
        'confidence: "high"\n'
        "findings: []\n"
        "unresolved_questions: []\n"
        "token_usage:\n"
        "  prompt_tokens: 200\n"
        "  completion_tokens: 50\n"
        "```\n"
    )


def _build_fixture_repo(base_dir: Path, task_id: str) -> tuple[Path, Path, Path, Path, Path]:
    src_repo = base_dir / f"src_{task_id}"
    src_repo.mkdir(parents=True, exist_ok=True)
    (src_repo / "src").mkdir()
    (src_repo / "src" / "Solver.cs").write_text("BUGGY\n", encoding="utf-8")
    (src_repo / "tests").mkdir()
    (src_repo / "tests" / "BasicTests.cs").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(src_repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(src_repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(src_repo), "config", "user.email", "t@localhost"], check=True)
    subprocess.run(["git", "-C", str(src_repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(src_repo), "commit", "-m", "base"], check=True, capture_output=True)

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
                    {"name": "Mock CI", "command": "grep -q FIXED src/Solver.cs"},
                ],
            }
        ),
        encoding="utf-8",
    )

    hidden_dir = base_dir / "hidden_assets" / task_id
    (hidden_dir / "overlay" / "tests").mkdir(parents=True, exist_ok=True)
    (hidden_dir / "overlay" / "tests" / "hidden_check.sh").write_text(
        "#!/usr/bin/env bash\ngrep -q FIXED src/Solver.cs\n",
        encoding="utf-8",
    )
    (hidden_dir / "eval_config.yaml").write_text(
        yaml.safe_dump({"hidden_test_command": "bash tests/hidden_check.sh"}),
        encoding="utf-8",
    )
    return src_repo, snaps, spec_path, profile_path, hidden_dir


class _CrashOnceTransport(InMemoryMockTransport):
    """InMemoryMockTransport that can inject a simulated process crash right after remote write."""

    def __init__(self) -> None:
        super().__init__()
        self.crash_after_create_pr_once = False
        self.crash_after_post_comment_once = False

    def create_pr(
        self, title: str, body: str, head_branch: str, base_branch: str, labels: list[str]
    ) -> str:
        pr_id = super().create_pr(title, body, head_branch, base_branch, labels)
        if self.crash_after_create_pr_once:
            self.crash_after_create_pr_once = False
            raise SystemExit("Simulated hard crash right after remote PR creation")
        return pr_id

    def post_comment(self, pr_id: str, body: str) -> str:
        cid = super().post_comment(pr_id, body)
        if self.crash_after_post_comment_once:
            self.crash_after_post_comment_once = False
            raise SystemExit("Simulated hard crash right after remote comment post")
        return cid


class _CrashOnSecondCandidateBackend(ExecutionBackend):
    """Wraps LocalSubprocessBackend and crashes on the 2nd candidate evaluation."""

    def __init__(self, inner: LocalSubprocessBackend, crash_on_call_no: int) -> None:
        self.inner = inner
        self.mode_name = inner.mode_name
        self.crash_on_call_no = crash_on_call_no
        self.calls = 0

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
        return self.inner.build_command(
            workdir=workdir,
            command=command,
            env=env,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
        )

    def run_command(
        self,
        *,
        workdir: Path,
        command: str,
        env: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        memory_limit_gib: float = 6.0,
        network: str = "none",
        nuget_cache_dir: Path | None = None,
    ) -> CommandResult:
        self.calls += 1
        if self.calls == self.crash_on_call_no:
            raise KeyboardInterrupt("Simulated hard crash mid-evaluation")
        return self.inner.run_command(
            workdir=workdir,
            command=command,
            env=env,
            timeout_sec=timeout_sec,
            memory_limit_gib=memory_limit_gib,
            network=network,
            nuget_cache_dir=nuget_cache_dir,
        )


class TestCG07ReconcileAndFaultInjection(unittest.TestCase):
    """S1 & S2: Startup reconcile and fault-injection tests across crash boundaries."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.src_repo, self.snaps, self.spec_path, self.profile_path, self.hidden_dir = (
            _build_fixture_repo(self.base, "CAL-01")
        )
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-01",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="S",
                difficulty_weight=1,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.hidden_dir),
            )
        )
        self.freeze_cfg = load_experiment_freeze(FREEZE_YAML)
        self.freeze_sha = "f" * 64

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_state_machine(
        self,
        *,
        cloud_client: CloudReviewClient,
        llm_calls: dict[str, int],
        hooks: RunExecutionHooks | None = None,
        workdirs_name: str = "workdirs",
    ) -> RunStateMachine:
        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            llm_calls["count"] += 1
            if req.worker_slot == "qwen4-slot-2":
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n// sibling\n"},
                    prompt_tokens=120,
                    completion_tokens=40,
                    gpu_occupancy_sec=0.3,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=100,
                completion_tokens=30,
                gpu_occupancy_sec=0.2,
            )

        return RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / workdirs_name,
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=hooks,
        )

    def test_s1_s2_crash_right_after_gate2_review_request_reconnects_without_duplicates(
        self,
    ) -> None:
        """Crash immediately after Gate 2 review request is committed -> reconnect, no duplicates."""
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        llm_calls = {"count": 0}

        def _crash_on_review_wait(
            run_id: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            # By the time _await_gate2_decision calls this hook, CREATE_PR and POST_REVIEW_REQUEST
            # have already been posted and committed.
            raise SystemExit("Simulated crash right after Gate 2 review request posted")

        sm_initial = self._make_state_machine(
            cloud_client=cloud_client,
            llm_calls=llm_calls,
            hooks=RunExecutionHooks(on_review_requested=_crash_on_review_wait),
            workdirs_name="wd_g2_crash",
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=self.freeze_sha,
            state_machine=sm_initial,
        )
        run_id = sched.enqueue_matrix(
            ["CAL-01"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="cg07g2"
        )[0]

        with self.assertRaises(SystemExit):
            sm_initial.execute_run(run_id)

        # Verify interrupted state: GATE2_REVIEWING, 1 candidate PENDING_GATE2, 1 PR, 1 comment
        self.assertEqual(self.db.get_run(run_id).state, RunState.GATE2_REVIEWING.value)
        cands_before = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(cands_before), 1)
        self.assertEqual(cands_before[0].disposition, CandidateDisposition.PENDING_GATE2.value)
        self.assertEqual(len(transport.prs), 1)
        self.assertEqual(len(transport.list_comments("1")), 1)
        self.assertEqual(llm_calls["count"], 1)

        # Reconcile on startup: must NOT reset to QUEUED; must reconnect in GATE2_REVIEWING
        report = reconcile_on_startup(
            self.db,
            self.sync,
            expected_freeze_sha256=self.freeze_sha,
            cloud_client=cloud_client,
        )
        self.assertEqual(self.db.get_run(run_id).state, RunState.GATE2_REVIEWING.value)
        self.assertEqual(len(report.reconnected_gate2_runs), 1)
        self.assertEqual(report.reconnected_gate2_runs[0]["run_id"], run_id)
        self.assertEqual(
            report.reconnected_gate2_runs[0]["candidate_id"], cands_before[0].candidate_id
        )
        self.assertEqual(report.reconnected_gate2_runs[0]["pr_remote_id"], "1")
        self.assertEqual(report.reconnected_gate2_runs[0]["review_request_remote_id"], "rc-1")

        # Reviewer posts APPROVE while orchestrator was down / on resume
        def _approve_hook(
            rid: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            req_id = compute_idem_key(
                rid,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            return [
                RemoteComment(
                    comment_id="rev-approve-1",
                    author="gemini-task-agent",
                    body=_make_review_yaml(
                        cand.candidate_id,
                        cand.patch_sha256,
                        "APPROVE",
                        review_request_id=req_id,
                    ),
                    created_at=utc_now_iso(),
                )
            ]

        sm_resume = self._make_state_machine(
            cloud_client=cloud_client,
            llm_calls=llm_calls,
            hooks=RunExecutionHooks(on_review_requested=_approve_hook),
            workdirs_name="wd_g2_resume",
        )
        sched_resume = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=self.freeze_sha,
            state_machine=sm_resume,
        )
        completed = sched_resume.run_all_queued()
        self.assertEqual(len(completed), 1)
        final_run = completed[0]
        self.assertEqual(final_run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(final_run.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(final_run.selected_candidate_id, cands_before[0].candidate_id)

        # No new LLM generation, no new candidate, no duplicate PR or review request!
        self.assertEqual(llm_calls["count"], 1)
        self.assertEqual(len(self.db.list_candidates_for_run(run_id)), 1)
        self.assertEqual(len(transport.prs), 1)
        orchestrator_comments = [
            c for c in transport.list_comments("1") if c.author == "swarm-orchestrator"
        ]
        self.assertEqual(len(orchestrator_comments), 1)

    def test_s1_s2_crash_right_after_external_op_send_reconciles_pending_without_reissue(
        self,
    ) -> None:
        """Crash right after remote post_comment (external_op still PENDING) -> reconcile & resume."""
        transport = _CrashOnceTransport()
        transport.crash_after_post_comment_once = True
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        llm_calls = {"count": 0}

        sm_initial = self._make_state_machine(
            cloud_client=cloud_client,
            llm_calls=llm_calls,
            workdirs_name="wd_ext_crash",
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=self.freeze_sha,
            state_machine=sm_initial,
        )
        run_id = sched.enqueue_matrix(
            ["CAL-01"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="cg07ext"
        )[0]

        with self.assertRaises(SystemExit):
            sm_initial.execute_run(run_id)

        # Remote already received the comment, but local DB still has POST_REVIEW_REQUEST as PENDING
        self.assertEqual(len(transport.prs), 1)
        self.assertEqual(len(transport.list_comments("1")), 1)
        pending_before = self.db.list_pending_external_ops()
        self.assertEqual(len(pending_before), 1)
        self.assertEqual(pending_before[0]["logical_op_type"], "POST_REVIEW_REQUEST")
        pending_idem_key = pending_before[0]["idem_key"]

        # Startup reconcile verifies remote by idem_key, marks COMMITTED, keeps GATE2_REVIEWING
        report = reconcile_on_startup(
            self.db,
            self.sync,
            expected_freeze_sha256=self.freeze_sha,
            cloud_client=cloud_client,
        )
        self.assertEqual(report.pending_external_ops, [])
        self.assertEqual(len(report.reconciled_external_ops), 1)
        self.assertEqual(report.reconciled_external_ops[0]["status"], ExternalOpStatus.COMMITTED.value)
        self.assertEqual(report.reconciled_external_ops[0]["remote_id"], "rc-1")
        self.assertEqual(self.db.get_run(run_id).state, RunState.GATE2_REVIEWING.value)

        op_after = self.db.get_external_op(pending_idem_key)
        self.assertEqual(op_after["status"], ExternalOpStatus.COMMITTED.value)
        self.assertEqual(op_after["remote_id"], "rc-1")

        # Resume and complete cleanly without duplicate external ops
        def _approve_hook(
            rid: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            req_id = compute_idem_key(
                rid,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            return [
                RemoteComment(
                    comment_id="rev-approve-ext-1",
                    author="gemini-task-agent",
                    body=_make_review_yaml(
                        cand.candidate_id,
                        cand.patch_sha256,
                        "APPROVE",
                        review_request_id=req_id,
                    ),
                    created_at=utc_now_iso(),
                )
            ]

        sm_resume = self._make_state_machine(
            cloud_client=cloud_client,
            llm_calls=llm_calls,
            hooks=RunExecutionHooks(on_review_requested=_approve_hook),
            workdirs_name="wd_ext_resume",
        )
        final_run = sm_resume.execute_run(run_id)
        self.assertEqual(final_run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(final_run.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(llm_calls["count"], 1)
        self.assertEqual(len(transport.prs), 1)
        orchestrator_comments = [
            c for c in transport.list_comments("1") if c.author == "swarm-orchestrator"
        ]
        self.assertEqual(len(orchestrator_comments), 1)

    def test_s1_s2_crash_after_create_pr_without_cloud_client_during_reconcile(self) -> None:
        """Crash right after CREATE_PR; offline reconcile leaves PENDING & GATE2_REVIEWING, then resume checks remote."""
        transport = _CrashOnceTransport()
        transport.crash_after_create_pr_once = True
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        llm_calls = {"count": 0}

        sm_initial = self._make_state_machine(
            cloud_client=cloud_client,
            llm_calls=llm_calls,
            workdirs_name="wd_pr_crash",
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=self.freeze_sha,
            state_machine=sm_initial,
        )
        run_id = sched.enqueue_matrix(
            ["CAL-01"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix="cg07pr"
        )[0]

        with self.assertRaises(SystemExit):
            sm_initial.execute_run(run_id)

        self.assertEqual(len(transport.prs), 1)
        pr_idem = compute_idem_key(run_id, "CREATE_PR", f"pr:{run_id}")
        self.assertEqual(self.db.get_external_op(pr_idem)["status"], ExternalOpStatus.PENDING.value)

        # Offline reconcile (cloud_client=None) must NOT reset run to QUEUED because external op started
        report = reconcile_on_startup(self.db, self.sync, expected_freeze_sha256=self.freeze_sha)
        self.assertIn(pr_idem, report.pending_external_ops)
        self.assertEqual(self.db.get_run(run_id).state, RunState.GATE2_REVIEWING.value)

        def _approve_hook(
            rid: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            req_id = compute_idem_key(
                rid,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            return [
                RemoteComment(
                    comment_id="rev-approve-pr-1",
                    author="gemini-task-agent",
                    body=_make_review_yaml(
                        cand.candidate_id,
                        cand.patch_sha256,
                        "APPROVE",
                        review_request_id=req_id,
                    ),
                    created_at=utc_now_iso(),
                )
            ]

        sm_resume = self._make_state_machine(
            cloud_client=cloud_client,
            llm_calls=llm_calls,
            hooks=RunExecutionHooks(on_review_requested=_approve_hook),
            workdirs_name="wd_pr_resume",
        )
        final_run = sm_resume.execute_run(run_id)
        self.assertEqual(final_run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(final_run.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(len(transport.prs), 1)
        self.assertEqual(llm_calls["count"], 1)

    def test_s1_only_runs_without_external_ops_reset_to_queued(self) -> None:
        """Runs without external_ops reset to QUEUED; runs with external_ops stay at checkpoint."""
        # Run A: G1 crashed in GATE1_VERIFYING with no external_ops -> resets to QUEUED
        self.db.create_run(
            RunRecord(
                run_id="run-no-ext",
                experiment_freeze_sha256=self.freeze_sha,
                task_id="CAL-01",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.GATE1_VERIFYING.value,
                started_at=utc_now_iso(),
            )
        )
        # Run B: G2 crashed in GENERATING on iter 2 after iter 1 already committed CREATE_PR -> stays REFINING
        self.db.create_run(
            RunRecord(
                run_id="run-with-ext",
                experiment_freeze_sha256=self.freeze_sha,
                task_id="CAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.GENERATING.value,
                started_at=utc_now_iso(),
            )
        )
        pr_key = compute_idem_key("run-with-ext", "CREATE_PR", "pr:run-with-ext")
        self.db.create_external_op_if_absent(pr_key, "run-with-ext", "CREATE_PR", "pr:run-with-ext")
        self.db.mark_external_op_status(pr_key, ExternalOpStatus.COMMITTED.value, remote_id="10")

        reconcile_on_startup(self.db, self.sync, expected_freeze_sha256=self.freeze_sha)
        self.assertEqual(self.db.get_run("run-no-ext").state, RunState.QUEUED.value)
        self.assertEqual(self.db.get_run("run-with-ext").state, RunState.REFINING.value)

    def test_s2_crash_mid_evaluation_resumes_without_duplicate_evals_and_reaches_evaluated(
        self,
    ) -> None:
        """Crash halfway through IndependentEvaluator (after cand 1, during cand 2) -> clean EVALUATED."""
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        llm_calls = {"count": 0}

        def _approve_hook(
            rid: str, pr_id: str, cand: CandidateRecord
        ) -> list[RemoteComment]:
            req_id = compute_idem_key(
                rid,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            return [
                RemoteComment(
                    comment_id="rev-g4-1",
                    author="gemini-task-agent",
                    body=_make_review_yaml(
                        cand.candidate_id,
                        cand.patch_sha256,
                        "APPROVE",
                        review_request_id=req_id,
                    ),
                    created_at=utc_now_iso(),
                )
            ]

        sm = self._make_state_machine(
            cloud_client=cloud_client,
            llm_calls=llm_calls,
            hooks=RunExecutionHooks(on_review_requested=_approve_hook),
            workdirs_name="wd_eval_crash",
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256=self.freeze_sha,
            state_machine=sm,
        )
        run_id = sched.enqueue_matrix(
            ["CAL-01"], arms=[Arm.G4_MULTI_WITH_CLOUD], run_prefix="cg07ev"
        )[0]
        completed = sched.run_all_queued()[0]
        self.assertEqual(completed.state, RunState.COMPLETED_AGENT_PHASE.value)
        cands = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(cands), 2)

        eval_temp_root = self.base / "eval_tmp"
        # Candidate 1 runs 2 commands (hidden test + 1 CI step); crash on call #3 (start of candidate 2)
        crashing_backend = _CrashOnSecondCandidateBackend(
            LocalSubprocessBackend(), crash_on_call_no=3
        )
        ev_crash = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=crashing_backend,
            snapshots_dir=self.snaps,
            eval_temp_root=eval_temp_root,
        )
        with self.assertRaises(KeyboardInterrupt):
            ev_crash.evaluate_run(run_id)

        # Simulate leftover temp dir from SIGKILL mid-evaluation
        stale_dir = eval_temp_root / f"{EVAL_TEMP_PREFIX}leftover_sigkill"
        stale_dir.mkdir(parents=True, exist_ok=True)
        (stale_dir / "junk.txt").write_text("stale", encoding="utf-8")

        # After crash: run is still COMPLETED_AGENT_PHASE, 1 of 2 candidates evaluated
        self.assertEqual(self.db.get_run(run_id).state, RunState.COMPLETED_AGENT_PHASE.value)
        evals_before = self.db.list_independent_evaluations(run_id)
        self.assertEqual(len(evals_before), 1)

        # Startup reconcile reports pending evaluation run and keeps state COMPLETED_AGENT_PHASE
        rec = reconcile_on_startup(self.db, self.sync, expected_freeze_sha256=self.freeze_sha)
        self.assertIn(run_id, rec.pending_evaluation_runs)
        self.assertEqual(self.db.get_run(run_id).state, RunState.COMPLETED_AGENT_PHASE.value)

        # Resume evaluation: sweeps stale temp dir, skips cand 1, evaluates cand 2, reaches EVALUATED
        counting_backend = _CrashOnSecondCandidateBackend(
            LocalSubprocessBackend(), crash_on_call_no=999
        )
        ev_resume = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=counting_backend,
            snapshots_dir=self.snaps,
            eval_temp_root=eval_temp_root,
        )
        res = ev_resume.evaluate_run(run_id)
        self.assertEqual(len(res), 2)
        self.assertEqual(len(self.db.list_independent_evaluations(run_id)), 2)
        self.assertEqual(self.db.get_run(run_id).state, RunState.EVALUATED.value)
        # Only candidate 2 executed (2 commands: hidden test + 1 CI step), candidate 1 was skipped
        self.assertEqual(counting_backend.calls, 2)
        self.assertFalse(stale_dir.exists())
        self.assertEqual(list(eval_temp_root.glob(f"{EVAL_TEMP_PREFIX}*")), [])

        claim_data = json.loads(
            (self.sync.ledger_repo_dir / "claims" / f"{run_id}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(claim_data["independent_verdict"], "PASS")


class TestCG07BackupBundleAndRPO(unittest.TestCase):
    """S3: Backup key alignment, atomic generational bundle, receipt confirmation, RPO, NOT_CONFIGURED."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "state" / "swarm.db"
        self.ledger_dir = self.base / "ledger_repo"
        self.staging_dir = self.base / "backup_staging"
        self.target_dir = self.base / "mock_mac_target"
        self.mirror_bare = self.base / "mock_mac_mirror" / "ledger_repo.git"
        self.mirror_bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", str(self.mirror_bare)],
            check=True,
            capture_output=True,
        )

        self.db = SwarmDB(self.db_path)
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.ledger_dir, self.db)
        self.sync.ensure_ledger_repo()
        self.freeze_manifest = build_freeze_manifest(FREEZE_YAML, PROTECTED_FILE)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _write_node_paths(self, *, backup_target: str, mirror_remote: str = "") -> Path:
        cfg_path = self.base / "node_paths.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "control_plane": {
                        "base_dir": str(self.base),
                        "db_path": str(self.db_path),
                        "ledger_repo_dir": str(self.ledger_dir),
                        "hidden_assets_dir": str(self.base / "hidden_assets"),
                        "protected_paths_file": str(PROTECTED_FILE),
                        "gate1_profiles_dir": str(REPO_ROOT / "config" / "gate1_profiles"),
                        "readonly_source_repo": "",
                    },
                    "compute_plane_mode_a": {
                        "host": "evo-x3",
                        "container_runtime": "docker",
                        "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                        "nuget_cache_dir": str(self.base / "nuget"),
                        "snapshots_dir": str(self.base / "snapshots"),
                        "workdirs_root": str(self.base / "workdirs"),
                        "strata_endpoint": "http://localhost:8080/v1/chat/completions",
                    },
                    "compute_plane_mode_b": {
                        "host": "k8-plus",
                        "ssh_target": "",
                        "container_runtime": "docker",
                        "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                        "nuget_cache_dir": str(self.base / "nuget"),
                        "snapshots_dir": str(self.base / "snapshots"),
                        "workdirs_root": str(self.base / "workdirs"),
                    },
                    "gateway_and_backup": {
                        "isolated_github_repo": "",
                        "backup_git_mirror_remote": mirror_remote,
                        "backup_sqlite_rsync_target": backup_target,
                        "backup_staging_dir": str(self.staging_dir),
                        "review_request_label": "swarm-review-requested",
                    },
                }
            ),
            encoding="utf-8",
        )
        return cfg_path

    def test_s3_node_paths_keys_aligned_and_unconfigured_returns_not_configured(self) -> None:
        """Template node_paths.yaml uses backup_sqlite_rsync_target; unset target -> NOT_CONFIGURED."""
        template_cfg = load_node_paths(NODE_PATHS_YAML)
        gw = template_cfg["gateway_and_backup"]
        self.assertIn("backup_sqlite_rsync_target", gw)
        self.assertIn("backup_git_mirror_remote", gw)
        self.assertNotIn("backup_sqlite_local_dir", gw)

        resolved = resolve_backup_config(template_cfg)
        self.assertIsNone(resolved["backup_sqlite_rsync_target"])

        # Manager directly returns NOT_CONFIGURED (never silent success)
        mgr = GenerationBackupManager(
            db=self.db,
            ledger_repo_dir=self.ledger_dir,
            staging_dir=self.staging_dir,
            backup_target=None,
        )
        res = mgr.create_and_transfer_bundle(freeze_manifest=self.freeze_manifest)
        self.assertEqual(res.status, BackupStatusCode.NOT_CONFIGURED.value)
        self.assertFalse(res.confirmed)

        st = mgr.get_backup_status()
        self.assertEqual(st.status, BackupStatusCode.NOT_CONFIGURED.value)
        self.assertFalse(st.configured)
        self.assertIsNone(st.last_confirmed_generation)

        # CLI `backup` with empty backup_sqlite_rsync_target returns exit code 3 and NOT_CONFIGURED
        np_path = self._write_node_paths(backup_target="")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "--freeze-config",
                    str(FREEZE_YAML),
                    "--node-paths",
                    str(np_path),
                    "backup",
                ]
            )
        self.assertEqual(rc, 3)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["result"]["status"], BackupStatusCode.NOT_CONFIGURED.value)
        self.assertFalse(payload["result"]["confirmed"])
        self.assertEqual(payload["backup"]["status"], BackupStatusCode.NOT_CONFIGURED.value)

    def test_s3_atomic_bundle_transfer_receipt_and_rpo_delta_tracking(self) -> None:
        """Same-generation bundle (Git HEAD + SQLite + freeze manifest) -> atomic confirm + RPO delta."""
        head_1 = self.sync.head_sha()
        mgr = GenerationBackupManager(
            db=self.db,
            ledger_repo_dir=self.ledger_dir,
            staging_dir=self.staging_dir,
            backup_target=str(self.target_dir),
            mirror_git_remote=str(self.mirror_bare),
        )
        res1 = mgr.create_and_transfer_bundle(freeze_manifest=self.freeze_manifest)
        self.assertTrue(res1.confirmed)
        self.assertEqual(res1.status, BackupStatusCode.CONFIRMED.value)
        self.assertEqual(res1.git_head_sha, head_1)
        self.assertIsNotNone(res1.generation_id)
        self.assertIsNotNone(res1.receipt_path)

        # Verify bundle files, receipt, and zero leftover temp directories
        dest_gen_dir = self.target_dir / str(res1.generation_id)
        self.assertTrue((dest_gen_dir / "git_head.json").is_file())
        self.assertTrue((dest_gen_dir / "swarm.db").is_file())
        self.assertTrue((dest_gen_dir / "freeze_manifest.json").is_file())
        self.assertTrue((dest_gen_dir / "bundle_manifest.json").is_file())
        self.assertTrue((dest_gen_dir / "RECEIPT.json").is_file())
        self.assertEqual(list(self.staging_dir.glob(".tmp-*")), [])
        self.assertEqual(list(self.target_dir.glob(".tmp-*")), [])

        ok, msg, manifest = GenerationBackupManager.verify_bundle_directory(dest_gen_dir)
        self.assertTrue(ok, msg)
        self.assertEqual(manifest["schema_version"], BACKUP_BUNDLE_SCHEMA_VERSION)
        receipt = json.loads((dest_gen_dir / "RECEIPT.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["schema_version"], BACKUP_RECEIPT_SCHEMA_VERSION)
        self.assertEqual(receipt["git_head_sha"], head_1)

        st1 = mgr.get_backup_status()
        self.assertEqual(st1.status, BackupStatusCode.UP_TO_DATE.value)
        self.assertFalse(st1.rpo_zero_assumed)
        self.assertFalse(st1.local_head_unbacked)
        self.assertEqual(st1.untransferred_generations, [])
        self.assertEqual(st1.last_confirmed_generation["generation_id"], res1.generation_id)

        # Advance local Git HEAD (simulating local commit before remote receipt -> non-zero RPO!)
        marker_file = self.ledger_dir / "audit" / "new_commit.jsonl"
        marker_file.write_text('{"event": "local_commit_2"}\n', encoding="utf-8")
        head_2 = self.sync.commit_ledger("audit: second commit", paths=[marker_file])
        self.assertNotEqual(head_1, head_2)

        st_gap = mgr.get_backup_status()
        self.assertEqual(st_gap.status, BackupStatusCode.PENDING_TRANSFER.value)
        self.assertTrue(st_gap.local_head_unbacked)
        self.assertEqual(st_gap.current_local_git_head, head_2)
        self.assertEqual(st_gap.last_confirmed_generation["git_head_sha"], head_1)

        # Corrupt destination bundle during transfer -> MUST fail verification and NOT record completion!
        def _corrupt_sqlite_copy(dest_tmp_dir: Path) -> None:
            (dest_tmp_dir / "swarm.db").write_bytes(b"CORRUPTED_SQLITE_BYTES")

        res_bad = mgr.create_and_transfer_bundle(
            freeze_manifest=self.freeze_manifest,
            post_transfer_hook=_corrupt_sqlite_copy,
        )
        self.assertFalse(res_bad.confirmed)
        self.assertEqual(res_bad.status, BackupStatusCode.VERIFICATION_FAILED.value)
        # Corrupted temp dir cleaned up; never promoted to final generation dir
        self.assertFalse((self.target_dir / str(res_bad.generation_id)).exists())
        self.assertEqual(list(self.target_dir.glob(".tmp-*")), [])

        # Last confirmed generation MUST remain gen 1, and failed gen 2 appears in untransferred delta
        st_after_fail = mgr.get_backup_status()
        self.assertEqual(st_after_fail.status, BackupStatusCode.PENDING_TRANSFER.value)
        self.assertEqual(
            st_after_fail.last_confirmed_generation["generation_id"], res1.generation_id
        )
        untransferred_ids = [g["generation_id"] for g in st_after_fail.untransferred_generations]
        self.assertIn(res_bad.generation_id, untransferred_ids)

    def test_s3_cli_backup_reads_backup_sqlite_rsync_target_and_confirms(self) -> None:
        """CLI `backup` and `status` read backup_sqlite_rsync_target from node_paths.yaml."""
        np_path = self._write_node_paths(
            backup_target=str(self.target_dir),
            mirror_remote=str(self.mirror_bare),
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "--freeze-config",
                    str(FREEZE_YAML),
                    "--node-paths",
                    str(np_path),
                    "backup",
                ]
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["result"]["confirmed"])
        self.assertEqual(out["result"]["status"], BackupStatusCode.CONFIRMED.value)
        self.assertEqual(out["backup"]["status"], BackupStatusCode.UP_TO_DATE.value)
        self.assertIsNotNone(out["backup"]["last_confirmed_generation"])


if __name__ == "__main__":
    unittest.main()
