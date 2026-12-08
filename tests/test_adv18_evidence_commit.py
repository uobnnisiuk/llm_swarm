"""SWARM-ADV-18 (SR-20) tests: evidence file Git tracking on state transitions, evaluator reuse, backup/restore, and Fail-Closed verify."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.backup_bundle import BackupStatusCode, GenerationBackupManager
from orchestrator.cloud_review_client import (
    CloudReviewClient,
    InMemoryMockTransport,
    RemoteComment,
)
from orchestrator.config import build_freeze_manifest, load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.evaluator import IndependentEvaluator
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Result, Gate1Runner
from orchestrator.idempotency import compute_idem_key
from orchestrator.llm_client import GenerationRequest, GenerationResponse, MockLLMClient
from orchestrator.main import cli_main
from orchestrator.models import (
    AgentVerdict,
    Arm,
    CandidateDisposition,
    CandidateRecord,
    CloudReviewRecord,
    Gate2Decision,
    IndependentEvaluationRecord,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.scheduler import ExperimentScheduler, reconcile_on_startup
from orchestrator.state_machine import RunExecutionHooks, RunStateMachine
from orchestrator.sync_backup import LedgerIntegrityError, LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
FREEZE_YAML = REPO_ROOT / "config" / "experiment_freeze.yaml"


def _git_ls_files(ledger_dir: Path, *paths: str) -> set[str]:
    cmd = ["git", "-C", str(ledger_dir), "ls-files", "-z"]
    if paths:
        cmd.extend(["--", *paths])
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return {entry for entry in res.stdout.split("\0") if entry}


def _make_base_task_fixture(base_dir: Path, task_id: str) -> tuple[Path, Path, Path, Path, Path]:
    src_repo = base_dir / "src_repo"
    src_repo.mkdir(parents=True)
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
                    {"name": "Mock build & test", "command": "grep -q FIXED src/Solver.cs"},
                ],
            }
        ),
        encoding="utf-8",
    )

    hidden_dir = base_dir / "hidden_assets" / task_id
    (hidden_dir / "overlay" / "tests").mkdir(parents=True)
    (hidden_dir / "overlay" / "tests" / "hidden_check.sh").write_text(
        "#!/usr/bin/env bash\ngrep -qx 'FIXED' src/Solver.cs\n",
        encoding="utf-8",
    )
    (hidden_dir / "eval_config.yaml").write_text(
        yaml.safe_dump({"hidden_test_command": "bash tests/hidden_check.sh"}),
        encoding="utf-8",
    )
    return src_repo, snaps, spec_path, profile_path, hidden_dir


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


class TestAdv18EvidenceCommit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        (
            self.src_repo,
            self.snaps,
            self.spec_path,
            self.profile_path,
            self.hidden_dir,
        ) = _make_base_task_fixture(self.base, "CAL-01")
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-01",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.hidden_dir),
            )
        )
        self.freeze_cfg = load_experiment_freeze(FREEZE_YAML)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _write_node_paths(
        self,
        *,
        backup_target: str,
        mirror_remote: str,
        staging_dir: Path,
    ) -> Path:
        cfg_path = self.base / "node_paths.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "control_plane": {
                        "base_dir": str(self.base),
                        "db_path": str(self.db.db_path),
                        "ledger_repo_dir": str(self.sync.ledger_repo_dir),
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
                        "snapshots_dir": str(self.snaps),
                        "workdirs_root": str(self.base / "workdirs"),
                        "strata_endpoint": "http://localhost:8080/v1/chat/completions",
                    },
                    "compute_plane_mode_b": {
                        "host": "k8-plus",
                        "ssh_target": "",
                        "container_runtime": "docker",
                        "dotnet_image": "mcr.microsoft.com/dotnet/sdk:8.0",
                        "nuget_cache_dir": str(self.base / "nuget"),
                        "snapshots_dir": str(self.snaps),
                        "workdirs_root": str(self.base / "workdirs"),
                    },
                    "gateway_and_backup": {
                        "isolated_github_repo": "",
                        "backup_git_mirror_remote": mirror_remote,
                        "backup_sqlite_rsync_target": backup_target,
                        "backup_staging_dir": str(staging_dir),
                        "review_request_label": "swarm-review-requested",
                    },
                }
            ),
            encoding="utf-8",
        )
        return cfg_path

    def _run_g2_to_approve(self, sync: LedgerSyncBackup, run_prefix: str) -> RunRecord:
        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            sync.ledger_repo_dir,
            reviewer_allowlist={"gemini-task-agent": "gemini-task-agent"},
        )
        review_counter = {"count": 0}

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            if req.iteration_no == 1:
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED_V1\n"},
                    prompt_tokens=1000,
                    completion_tokens=200,
                    gpu_occupancy_sec=1.0,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=900,
                completion_tokens=180,
                gpu_occupancy_sec=1.0,
            )

        def _review_hook(run_id: str, pr_id: str, cand: CandidateRecord) -> list[RemoteComment]:
            review_counter["count"] += 1
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            decision = "REQUEST_CHANGES" if cand.iteration_no == 1 else "APPROVE"
            body = (
                "```yaml\n"
                'schema_version: "v1"\n'
                f'review_request_id: "{req_id}"\n'
                f'target_candidate_id: "{cand.candidate_id}"\n'
                f'target_patch_sha256: "{cand.patch_sha256}"\n'
                'reviewer_model_id: "gemini-task-agent"\n'
                f'decision: "{decision}"\n'
                'confidence: "high"\n'
                "findings: []\n"
                "unresolved_questions: []\n"
                "token_usage:\n"
                "  prompt_tokens: 400\n"
                "  completion_tokens: 100\n"
                "```\n"
            )
            return [
                RemoteComment(
                    comment_id=f"adv18-rev-{review_counter['count']}",
                    author="gemini-task-agent",
                    body=body,
                    created_at=utc_now_iso(),
                )
            ]

        sm = RunStateMachine(
            db=self.db,
            sync_backup=sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / f"workdirs_{run_prefix}",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_review_hook),
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="a" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-01"], arms=[Arm.G2_SINGLE_WITH_CLOUD], run_prefix=run_prefix)
        completed = sched.run_all_queued()
        self.assertEqual(len(completed), 1)
        return completed[0]

    def _seed_completed_run_for_eval(self, run_id: str, cand_id: str) -> tuple[str, str]:
        patch_text = _make_patch(self.src_repo, "FIXED\n")
        patch_rel = f"patches/{cand_id}.patch"
        patch_abs = self.sync.ledger_repo_dir / patch_rel
        patch_abs.parent.mkdir(parents=True, exist_ok=True)
        patch_abs.write_text(patch_text, encoding="utf-8")
        patch_sha = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()

        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="b" * 64,
                task_id="CAL-01",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                agent_verdict=AgentVerdict.CLAIMED_VERIFIED.value,
                selected_candidate_id=cand_id,
                wall_time_sec=10.0,
                gpu_occupancy_sec=5.0,
                local_prompt_tokens=100,
                local_completion_tokens=20,
            )
        )
        self.db.insert_candidate(
            CandidateRecord(
                candidate_id=cand_id,
                run_id=run_id,
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path=patch_rel,
                patch_sha256=patch_sha,
                gate1_passed=1,
                gate1_duration_sec=1.0,
                gate1_peak_rss_mib=64.0,
                gate2_decision=Gate2Decision.NOT_APPLICABLE.value,
                disposition=CandidateDisposition.SELECTED_FINAL.value,
                rejection_reason=None,
                created_at=utc_now_iso(),
            )
        )
        self.sync.commit_state_transition(
            run_id,
            new_state=RunState.COMPLETED_AGENT_PHASE.value,
            audit_event={"event": "seeded_completed", "run_id": run_id},
            extra_paths=[patch_abs],
        )
        return patch_rel, patch_sha

    def test_t1_gate2_raw_review_paths_tracked_after_approve(self) -> None:
        run = self._run_g2_to_approve(self.sync, run_prefix="t1")
        self.assertEqual(run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(run.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)

        cands = self.db.list_candidates_for_run(run.run_id)
        review_paths: list[str] = []
        for cand in cands:
            for rev in self.db.list_cloud_reviews(cand.candidate_id):
                review_paths.append(rev.raw_review_path)

        self.assertGreaterEqual(len(review_paths), 2)
        tracked_reviews = _git_ls_files(self.sync.ledger_repo_dir, "reviews/")
        for rel_path in review_paths:
            self.assertTrue((self.sync.ledger_repo_dir / rel_path).is_file())
            self.assertIn(rel_path, tracked_reviews)

        self.sync.verify_integrity_fail_closed()

    def test_t2a_evaluate_reused_row_commits_untracked_log(self) -> None:
        run_id = "run-t2a"
        cand_id = "cand-t2a-1"
        _, patch_sha = self._seed_completed_run_for_eval(run_id, cand_id)

        # Simulate SIGKILL window: DB row inserted and log written to disk, but not yet git-added.
        log_rel = f"audit/eval_{cand_id}.log"
        log_abs = self.sync.ledger_repo_dir / log_rel
        log_abs.parent.mkdir(parents=True, exist_ok=True)
        log_abs.write_text("status=EVALUATED\nindependent_verdict=PASS\n", encoding="utf-8")

        self.db.insert_independent_evaluation(
            IndependentEvaluationRecord(
                candidate_id=cand_id,
                run_id=run_id,
                evaluated_patch_sha256=patch_sha,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=None,
                minimality_score=None,
                root_cause_score=None,
                independent_verdict="PASS",
                evaluator_log_path=log_rel,
                evaluated_at=utc_now_iso(),
            )
        )
        self.assertNotIn(log_rel, _git_ls_files(self.sync.ledger_repo_dir))

        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        results = evaluator.evaluate_run(run_id)
        self.assertEqual(len(results), 1)
        self.assertEqual(self.db.get_run(run_id).state, RunState.EVALUATED.value)
        self.assertIn(log_rel, _git_ls_files(self.sync.ledger_repo_dir))
        self.sync.verify_integrity_fail_closed()

    def test_t2b_evaluate_reused_row_missing_log_fails_closed(self) -> None:
        run_id = "run-t2b"
        cand_id = "cand-t2b-1"
        _, patch_sha = self._seed_completed_run_for_eval(run_id, cand_id)

        missing_log_rel = f"audit/eval_{cand_id}.log"
        self.assertFalse((self.sync.ledger_repo_dir / missing_log_rel).exists())

        self.db.insert_independent_evaluation(
            IndependentEvaluationRecord(
                candidate_id=cand_id,
                run_id=run_id,
                evaluated_patch_sha256=patch_sha,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=None,
                minimality_score=None,
                root_cause_score=None,
                independent_verdict="PASS",
                evaluator_log_path=missing_log_rel,
                evaluated_at=utc_now_iso(),
            )
        )

        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        with self.assertRaises(LedgerIntegrityError):
            evaluator.evaluate_run(run_id)

        self.assertEqual(self.db.get_run(run_id).state, RunState.COMPLETED_AGENT_PHASE.value)

    def test_t3_backup_and_restore_preserves_review_and_evaluator_evidence(self) -> None:
        mirror_bare = self.base / "backup" / "ledger_repo.git"
        mirror_bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", str(mirror_bare)],
            check=True,
            capture_output=True,
        )
        sqlite_snaps = self.base / "backup" / "sqlite_snapshots"
        sync_with_backup = LedgerSyncBackup(
            self.sync.ledger_repo_dir,
            self.db,
            mirror_git_remote=str(mirror_bare),
            sqlite_backup_dir=sqlite_snaps,
        )

        run = self._run_g2_to_approve(sync_with_backup, run_prefix="t3")
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=sync_with_backup,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        ev_records = evaluator.evaluate_run(run.run_id)
        self.assertGreaterEqual(len(ev_records), 2)

        final_run = self.db.get_run(run.run_id)
        self.assertIsNotNone(final_run)
        self.assertEqual(final_run.state, RunState.EVALUATED.value)
        assert final_run.ledger_git_sha is not None

        matching_snaps = sorted(sqlite_snaps.glob(f"*_{final_run.ledger_git_sha[:12]}.db"))
        self.assertTrue(matching_snaps, "Expected SQLite snapshot for final EVALUATED commit")
        latest_snap = matching_snaps[-1]

        restore_ledger_dir = self.base / "restored" / "ledger_repo"
        restore_db_path = self.base / "restored" / "swarm.db"
        restored_db, restored_sync = LedgerSyncBackup.restore_from_backup(
            mirror_bare,
            latest_snap,
            restore_ledger_dir,
            restore_db_path,
        )
        try:
            restored_cands = restored_db.list_candidates_for_run(run.run_id)
            expected_review_paths: list[str] = []
            expected_eval_paths: list[str] = []
            for cand in restored_cands:
                for rev in restored_db.list_cloud_reviews(cand.candidate_id):
                    expected_review_paths.append(rev.raw_review_path)
                ev = restored_db.get_independent_evaluation(cand.candidate_id)
                if ev is not None:
                    expected_eval_paths.append(ev.evaluator_log_path)

            self.assertGreaterEqual(len(expected_review_paths), 2)
            self.assertGreaterEqual(len(expected_eval_paths), 2)

            tracked_restored = _git_ls_files(restore_ledger_dir)
            for rel_path in expected_review_paths + expected_eval_paths:
                self.assertTrue(
                    (restore_ledger_dir / rel_path).is_file(),
                    f"Missing restored evidence file: {rel_path}",
                )
                self.assertIn(rel_path, tracked_restored)
            restored_sync.verify_integrity_fail_closed()
        finally:
            restored_db.close()

    def test_t4a_sync_backups_sweeps_untracked_raw_review_into_git(self) -> None:
        run_id = "run-t4a"
        cand_id = "cand-t4a-1"
        _, patch_sha = self._seed_completed_run_for_eval(run_id, cand_id)

        untracked_rel = "reviews/rev-untracked-t4a.md"
        untracked_abs = self.sync.ledger_repo_dir / untracked_rel
        untracked_abs.parent.mkdir(parents=True, exist_ok=True)
        untracked_abs.write_text("# raw review not yet tracked in git\n", encoding="utf-8")

        self.db.insert_cloud_review(
            CloudReviewRecord(
                review_id="rev-untracked-t4a",
                run_id=run_id,
                candidate_id=cand_id,
                reviewed_patch_sha256=patch_sha,
                reviewer_model_id="gemini-task-agent",
                decision="APPROVE",
                confidence="high",
                remote_comment_id="c-t4a-1",
                raw_review_path=untracked_rel,
                wait_time_sec=1.0,
                is_hash_valid=1,
                created_at=utc_now_iso(),
            )
        )
        self.assertTrue(untracked_abs.is_file())
        self.assertNotIn(untracked_rel, _git_ls_files(self.sync.ledger_repo_dir))

        # Untracked-but-present file is permitted by verify_integrity_fail_closed (crash-window semantics)
        self.sync.verify_integrity_fail_closed()

        # sync_backups sweeps untracked DB-referenced evidence into a dedicated commit
        self.sync.sync_backups(self.sync.head_sha())
        self.assertIn(untracked_rel, _git_ls_files(self.sync.ledger_repo_dir))

        # Subsequent sync_backups with no untracked evidence does not create an empty commit
        head_after_sweep = self.sync.head_sha()
        self.sync.sync_backups(head_after_sweep)
        self.assertEqual(self.sync.head_sha(), head_after_sweep)

    def test_t4b_verify_integrity_fail_closed_rejects_missing_evidence_file(self) -> None:
        run_id = "run-t4b"
        cand_id = "cand-t4b-1"
        _, patch_sha = self._seed_completed_run_for_eval(run_id, cand_id)

        missing_rel = "reviews/rev-missing-t4b.md"
        self.assertFalse((self.sync.ledger_repo_dir / missing_rel).exists())

        self.db.insert_cloud_review(
            CloudReviewRecord(
                review_id="rev-missing-t4b",
                run_id=run_id,
                candidate_id=cand_id,
                reviewed_patch_sha256=patch_sha,
                reviewer_model_id="gemini-task-agent",
                decision="APPROVE",
                confidence="high",
                remote_comment_id="c-t4b-1",
                raw_review_path=missing_rel,
                wait_time_sec=1.0,
                is_hash_valid=1,
                created_at=utc_now_iso(),
            )
        )

        with self.assertRaises(LedgerIntegrityError) as ctx:
            self.sync.verify_integrity_fail_closed()
        err_msg = str(ctx.exception)
        self.assertIn(run_id, err_msg)
        self.assertIn(cand_id, err_msg)
        self.assertIn(missing_rel, err_msg)

    def test_t5_cli_backup_sweeps_untracked_evidence_and_restores_cleanly(self) -> None:
        run_id = "run-t5"
        cand_id = "cand-t5-1"
        _, patch_sha = self._seed_completed_run_for_eval(run_id, cand_id)

        # Simulate SIGKILL window: DB rows exist and evidence files exist on disk, but neither is git-tracked.
        eval_log_rel = f"audit/eval_{cand_id}.log"
        eval_log_abs = self.sync.ledger_repo_dir / eval_log_rel
        eval_log_abs.parent.mkdir(parents=True, exist_ok=True)
        eval_log_abs.write_text("status=EVALUATED\nindependent_verdict=PASS\n", encoding="utf-8")
        self.db.insert_independent_evaluation(
            IndependentEvaluationRecord(
                candidate_id=cand_id,
                run_id=run_id,
                evaluated_patch_sha256=patch_sha,
                hidden_tests_passed=1,
                ci_full_harness_passed=1,
                spec_coverage_score=None,
                minimality_score=None,
                root_cause_score=None,
                independent_verdict="PASS",
                evaluator_log_path=eval_log_rel,
                evaluated_at=utc_now_iso(),
            )
        )

        review_rel = "reviews/rev-untracked-t5.md"
        review_abs = self.sync.ledger_repo_dir / review_rel
        review_abs.parent.mkdir(parents=True, exist_ok=True)
        review_abs.write_text("# raw review written before crash\n", encoding="utf-8")
        self.db.insert_cloud_review(
            CloudReviewRecord(
                review_id="rev-untracked-t5",
                run_id=run_id,
                candidate_id=cand_id,
                reviewed_patch_sha256=patch_sha,
                reviewer_model_id="gemini-task-agent",
                decision="APPROVE",
                confidence="high",
                remote_comment_id="c-t5-1",
                raw_review_path=review_rel,
                wait_time_sec=1.0,
                is_hash_valid=1,
                created_at=utc_now_iso(),
            )
        )

        self.assertTrue(eval_log_abs.is_file())
        self.assertTrue(review_abs.is_file())
        tracked_before = _git_ls_files(self.sync.ledger_repo_dir)
        self.assertNotIn(eval_log_rel, tracked_before)
        self.assertNotIn(review_rel, tracked_before)
        head_before = self.sync.head_sha()

        mirror_bare = self.base / "backup_t5" / "ledger_repo.git"
        mirror_bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", str(mirror_bare)],
            check=True,
            capture_output=True,
        )
        target_dir = self.base / "backup_t5" / "target"
        staging_dir = self.base / "backup_t5" / "staging"
        np_path = self._write_node_paths(
            backup_target=str(target_dir),
            mirror_remote=str(mirror_bare),
            staging_dir=staging_dir,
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
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["result"]["confirmed"])
        self.assertEqual(payload["result"]["status"], BackupStatusCode.CONFIRMED.value)

        tracked_after = _git_ls_files(self.sync.ledger_repo_dir)
        self.assertIn(eval_log_rel, tracked_after)
        self.assertIn(review_rel, tracked_after)

        head_after = self.sync.head_sha()
        self.assertNotEqual(head_after, head_before)

        generation_id = payload["result"]["generation_id"]
        self.assertIsNotNone(generation_id)
        dest_gen_dir = target_dir / str(generation_id)
        git_head_doc = json.loads((dest_gen_dir / "git_head.json").read_text(encoding="utf-8"))
        self.assertEqual(git_head_doc["git_head_sha"], head_after)
        self.assertEqual(payload["result"]["git_head_sha"], head_after)

        ok, msg, _ = GenerationBackupManager.verify_bundle_directory(dest_gen_dir)
        self.assertTrue(ok, msg)

        restore_ledger_dir = self.base / "restored_t5" / "ledger_repo"
        restore_db_path = self.base / "restored_t5" / "swarm.db"
        restored_db, restored_sync = LedgerSyncBackup.restore_from_backup(
            mirror_bare,
            dest_gen_dir / "swarm.db",
            restore_ledger_dir,
            restore_db_path,
        )
        try:
            report = reconcile_on_startup(restored_db, restored_sync)
            self.assertGreaterEqual(len(report.checked_git_shas), 1)

            restored_cands = restored_db.list_candidates_for_run(run_id)
            expected_review_paths: list[str] = []
            expected_eval_paths: list[str] = []
            for cand in restored_cands:
                for rev in restored_db.list_cloud_reviews(cand.candidate_id):
                    expected_review_paths.append(rev.raw_review_path)
                ev = restored_db.get_independent_evaluation(cand.candidate_id)
                if ev is not None:
                    expected_eval_paths.append(ev.evaluator_log_path)

            self.assertEqual(expected_review_paths, [review_rel])
            self.assertEqual(expected_eval_paths, [eval_log_rel])

            tracked_restored = _git_ls_files(restore_ledger_dir)
            for rel_path in expected_review_paths + expected_eval_paths:
                self.assertTrue(
                    (restore_ledger_dir / rel_path).is_file(),
                    f"Missing restored evidence file: {rel_path}",
                )
                self.assertIn(rel_path, tracked_restored)
            restored_sync.verify_integrity_fail_closed()
        finally:
            restored_db.close()

    def test_t6_generation_bundle_backup_and_restore_preserves_evidence(self) -> None:
        mirror_bare = self.base / "backup_t6" / "ledger_repo.git"
        mirror_bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", str(mirror_bare)],
            check=True,
            capture_output=True,
        )
        staging_dir = self.base / "backup_t6" / "staging"
        target_dir = self.base / "backup_t6" / "target"

        run = self._run_g2_to_approve(self.sync, run_prefix="t6")
        evaluator = IndependentEvaluator(
            db=self.db,
            sync_backup=self.sync,
            backend=LocalSubprocessBackend(),
            snapshots_dir=self.snaps,
        )
        ev_records = evaluator.evaluate_run(run.run_id)
        self.assertGreaterEqual(len(ev_records), 2)

        final_run = self.db.get_run(run.run_id)
        self.assertIsNotNone(final_run)
        self.assertEqual(final_run.state, RunState.EVALUATED.value)

        backup_mgr = GenerationBackupManager(
            db=self.db,
            ledger_repo_dir=self.sync.ledger_repo_dir,
            staging_dir=staging_dir,
            backup_target=str(target_dir),
            mirror_git_remote=str(mirror_bare),
        )
        freeze_manifest = build_freeze_manifest(FREEZE_YAML, PROTECTED_FILE)
        res = backup_mgr.create_and_transfer_bundle(freeze_manifest=freeze_manifest)
        self.assertTrue(res.confirmed)
        self.assertEqual(res.status, BackupStatusCode.CONFIRMED.value)
        self.assertIsNotNone(res.generation_id)
        self.assertEqual(res.git_head_sha, self.sync.head_sha())

        dest_gen_dir = target_dir / str(res.generation_id)
        ok, msg, _ = GenerationBackupManager.verify_bundle_directory(dest_gen_dir)
        self.assertTrue(ok, msg)

        restore_ledger_dir = self.base / "restored_t6" / "ledger_repo"
        restore_db_path = self.base / "restored_t6" / "swarm.db"
        restored_db, restored_sync = LedgerSyncBackup.restore_from_backup(
            mirror_bare,
            dest_gen_dir / "swarm.db",
            restore_ledger_dir,
            restore_db_path,
        )
        try:
            restored_cands = restored_db.list_candidates_for_run(run.run_id)
            expected_review_paths: list[str] = []
            expected_eval_paths: list[str] = []
            for cand in restored_cands:
                for rev in restored_db.list_cloud_reviews(cand.candidate_id):
                    expected_review_paths.append(rev.raw_review_path)
                ev = restored_db.get_independent_evaluation(cand.candidate_id)
                if ev is not None:
                    expected_eval_paths.append(ev.evaluator_log_path)

            self.assertGreaterEqual(len(expected_review_paths), 2)
            self.assertGreaterEqual(len(expected_eval_paths), 2)

            tracked_restored = _git_ls_files(restore_ledger_dir)
            for rel_path in expected_review_paths + expected_eval_paths:
                self.assertTrue(
                    (restore_ledger_dir / rel_path).is_file(),
                    f"Missing restored evidence file: {rel_path}",
                )
                self.assertIn(rel_path, tracked_restored)
            restored_sync.verify_integrity_fail_closed()
            reconcile_on_startup(restored_db, restored_sync)
        finally:
            restored_db.close()

    def _run_g3_with_slot2_abort(
        self, *, slot2_result: Gate1Result, run_prefix: str
    ) -> RunRecord:
        class _StubMultiSlotGate1Runner:
            def __init__(self, second_result: Gate1Result) -> None:
                self.protected_paths_file = PROTECTED_FILE
                self._second_result = second_result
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
                return self._second_result

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            return GenerationResponse(
                file_edits={"src/Solver.cs": f"FIXED_{req.worker_slot}\n"},
                prompt_tokens=100,
                completion_tokens=50,
                gpu_occupancy_sec=0.5,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=_StubMultiSlotGate1Runner(slot2_result),  # type: ignore[arg-type]
            workdirs_root=self.base / f"workdirs_{run_prefix}",
            snapshots_dir=self.snaps,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="a" * 64,
            state_machine=sm,
        )
        sched.enqueue_matrix(["CAL-01"], arms=[Arm.G3_MULTI_NO_CLOUD], run_prefix=run_prefix)
        completed = sched.run_all_queued()
        self.assertEqual(len(completed), 1)
        return completed[0]

    def test_t7_g3_early_return_oom_tracks_slot1_patch(self) -> None:
        slot2_oom = Gate1Result(
            passed=False,
            exit_code=137,
            duration_sec=0.1,
            peak_rss_mib=None,
            oom_killed=True,
            failed_step="Mock build & test",
            error_summary="OOMKilled (exit 137)",
        )
        run = self._run_g3_with_slot2_abort(slot2_result=slot2_oom, run_prefix="t7")
        self.assertEqual(run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(run.agent_verdict, AgentVerdict.RESOURCE_ABORTED.value)

        cands = self.db.list_candidates_for_run(run.run_id)
        self.assertEqual(len(cands), 1)
        slot1_cand = cands[0]
        self.assertEqual(slot1_cand.worker_slot, "qwen4-slot-1")
        self.assertTrue((self.sync.ledger_repo_dir / slot1_cand.patch_path).is_file())
        self.assertIn(slot1_cand.patch_path, _git_ls_files(self.sync.ledger_repo_dir))

    def test_t8_g3_early_return_timeout_tracks_slot1_patch(self) -> None:
        slot2_timeout = Gate1Result(
            passed=False,
            exit_code=124,
            duration_sec=0.1,
            peak_rss_mib=None,
            timed_out=True,
            failed_step="Mock build & test",
            error_summary="Gate 1 step timed out",
        )
        run = self._run_g3_with_slot2_abort(slot2_result=slot2_timeout, run_prefix="t8")
        self.assertEqual(run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(run.agent_verdict, AgentVerdict.TIMEOUT.value)

        cands = self.db.list_candidates_for_run(run.run_id)
        self.assertEqual(len(cands), 1)
        slot1_cand = cands[0]
        self.assertEqual(slot1_cand.worker_slot, "qwen4-slot-1")
        self.assertTrue((self.sync.ledger_repo_dir / slot1_cand.patch_path).is_file())
        self.assertIn(slot1_cand.patch_path, _git_ls_files(self.sync.ledger_repo_dir))

    def test_t9_crash_window_reconcile_tracks_untracked_patch(self) -> None:
        run_id = "run-t9"
        cand_id = "cand-t9-1"
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="c" * 64,
                task_id="CAL-01",
                arm=Arm.G3_MULTI_NO_CLOUD.value,
                state=RunState.GATE1_VERIFYING.value,
            )
        )
        self.sync.commit_state_transition(
            run_id,
            new_state=RunState.GATE1_VERIFYING.value,
            audit_event={"event": "enter_gate1", "run_id": run_id},
        )

        # Simulate SIGKILL window: candidate row inserted and patch file written, but not git-tracked.
        patch_text = _make_patch(self.src_repo, "FIXED\n")
        patch_rel = f"patches/{cand_id}.patch"
        patch_abs = self.sync.ledger_repo_dir / patch_rel
        patch_abs.parent.mkdir(parents=True, exist_ok=True)
        patch_abs.write_text(patch_text, encoding="utf-8")
        patch_sha = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()

        self.db.insert_candidate(
            CandidateRecord(
                candidate_id=cand_id,
                run_id=run_id,
                iteration_no=1,
                worker_slot="qwen4-slot-1",
                patch_path=patch_rel,
                patch_sha256=patch_sha,
                gate1_passed=1,
                gate1_duration_sec=0.5,
                gate1_peak_rss_mib=32.0,
                gate2_decision=Gate2Decision.NOT_APPLICABLE.value,
                disposition=CandidateDisposition.SELECTED_FINAL.value,
                rejection_reason=None,
                created_at=utc_now_iso(),
            )
        )

        self.assertTrue(patch_abs.is_file())
        self.assertNotIn(patch_rel, _git_ls_files(self.sync.ledger_repo_dir))
        # Untracked-but-present patch must not cause verify_integrity_fail_closed to fail.
        self.sync.verify_integrity_fail_closed()

        reconcile_on_startup(self.db, self.sync)

        recovered = self.db.get_run(run_id)
        self.assertIsNotNone(recovered)
        assert recovered is not None
        self.assertEqual(recovered.state, RunState.QUEUED.value)
        self.assertIn(patch_rel, _git_ls_files(self.sync.ledger_repo_dir))
        self.sync.verify_integrity_fail_closed()

        prior_cand = self.db.get_candidate(cand_id)
        self.assertIsNotNone(prior_cand)
        assert prior_cand is not None
        self.assertEqual(prior_cand.disposition, CandidateDisposition.SUPERSEDED.value)
        self.assertEqual(
            prior_cand.rejection_reason,
            f"Superseded during crash reconcile from {RunState.GATE1_VERIFYING.value}",
        )

        # Re-execute the recovered run to completion and verify SELECTED_FINAL invariant (SR-22).
        def _llm_handler(_req: GenerationRequest) -> GenerationResponse:
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=100,
                completion_tokens=20,
                gpu_occupancy_sec=0.5,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs_t9_rerun",
            snapshots_dir=self.snaps,
        )
        sched = ExperimentScheduler(
            db=self.db,
            sync=self.sync,
            freeze_cfg=self.freeze_cfg,
            freeze_sha256="c" * 64,
            state_machine=sm,
        )
        completed = sched.run_all_queued()
        self.assertEqual(len(completed), 1)
        final_run = completed[0]
        self.assertEqual(final_run.run_id, run_id)
        self.assertEqual(final_run.state, RunState.COMPLETED_AGENT_PHASE.value)
        self.assertEqual(final_run.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertIsNotNone(final_run.selected_candidate_id)

        final_cands = self.db.list_candidates_for_run(run_id)
        selected_cands = [
            c for c in final_cands if c.disposition == CandidateDisposition.SELECTED_FINAL.value
        ]
        self.assertEqual(len(selected_cands), 1)
        self.assertEqual(selected_cands[0].candidate_id, final_run.selected_candidate_id)
        self.assertNotEqual(selected_cands[0].candidate_id, cand_id)
        prior_after = self.db.get_candidate(cand_id)
        assert prior_after is not None
        self.assertEqual(prior_after.disposition, CandidateDisposition.SUPERSEDED.value)


if __name__ == "__main__":
    unittest.main()
