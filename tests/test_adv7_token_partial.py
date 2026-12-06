"""SWARM-ADV-7 tests: partial token missingness, N/A channel accounting, and NULL Gate 1 metrics."""

from __future__ import annotations

import json
import sqlite3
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
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.idempotency import compute_idem_key
from orchestrator.llm_client import (
    GenerationRequest,
    GenerationResponse,
    MockLLMClient,
)
from orchestrator.models import (
    Arm,
    CandidateDisposition,
    CandidateRecord,
    RunRecord,
    RunState,
    TaskRecord,
)
from orchestrator.state_machine import RunExecutionHooks, RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.report_generator import compute_split_report, render_markdown_report
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"


def _make_base_snapshot(base_dir: Path, task_id: str) -> tuple[Path, Path, Path]:
    src_repo = base_dir / f"src_repo_{task_id}"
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
    subprocess.run(["git", "-C", str(src_repo), "config", "user.email", "t@localhost"], check=True)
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
    return snaps, spec_path, profile_path


class TestAdv7TokenPartialAndNullMetrics(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "state" / "swarm.db"
        self.db = SwarmDB(self.db_path)
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.freeze_cfg = load_experiment_freeze(REPO_ROOT / "config" / "experiment_freeze.yaml")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _register_task(self, task_id: str, split: str = "evaluation") -> Path:
        snaps, spec_path, profile_path = _make_base_snapshot(self.base, task_id)
        self.db.upsert_task(
            TaskRecord(
                task_id=task_id,
                split=split,
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(spec_path),
                gate1_profile_path=str(profile_path),
                hidden_eval_dir=str(self.base / "hidden_assets" / task_id),
            )
        )
        return snaps

    def _fetch_raw_token_row(self, run_id: str) -> tuple[int | None, int | None, int | None, int | None]:
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                """
                SELECT local_prompt_tokens, local_completion_tokens,
                       cloud_prompt_tokens, cloud_completion_tokens
                FROM runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            assert row is not None
            return row[0], row[1], row[2], row[3]
        finally:
            conn.close()

    def _read_audit_events(self, run_id: str) -> list[dict[str, object]]:
        audit_path = self.sync.ledger_repo_dir / "audit" / f"{run_id}.jsonl"
        lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return [json.loads(ln) for ln in lines]

    def _read_claim(self, run_id: str) -> dict[str, object]:
        claim_path = self.sync.ledger_repo_dir / "claims" / f"{run_id}.json"
        return json.loads(claim_path.read_text(encoding="utf-8"))

    def test_local_partial_missing_nulls_run_tokens_and_records_detail_and_audit(self) -> None:
        """G3 shape: 1 of 2 local generation slots lacks usage -> run local tokens NULL, cov < 100%."""
        snaps = self._register_task("EVAL-01")
        freeze_sha = "a" * 64

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            if req.worker_slot == "qwen4-slot-1":
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED slot1\n"},
                    prompt_tokens=120,
                    completion_tokens=40,
                    gpu_occupancy_sec=0.4,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED slot2\n"},
                prompt_tokens=None,
                completion_tokens=None,
                gpu_occupancy_sec=0.5,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs",
            snapshots_dir=snaps,
        )

        run_id = "run-g3-local-partial"
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G3_MULTI_NO_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )
        sm.execute_run(run_id)

        # DB persists NULL for local channel when any call missed usage
        self.assertEqual(self._fetch_raw_token_row(run_id), (None, None, None, None))

        # Report coverage must NOT be 100%
        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)
        g3_tu = report["arms"][Arm.G3_MULTI_NO_CLOUD.value]["resources"]["token_usage"]
        self.assertIsNone(g3_tu["local_prompt_tokens"]["total"])
        self.assertEqual(g3_tu["local_prompt_tokens"]["observed_count"], 0)
        self.assertEqual(g3_tu["local_prompt_tokens"]["missing_count"], 1)
        self.assertEqual(g3_tu["local_prompt_tokens"]["coverage"], 0.0)
        self.assertLess(g3_tu["local_prompt_tokens"]["coverage"], 1.0)

        # Audit log records token_usage_missing event for local channel
        events = self._read_audit_events(run_id)
        missing_events = [
            ev
            for ev in events
            if ev.get("event") == "token_usage_missing" and ev.get("channel") == "local"
        ]
        self.assertEqual(len(missing_events), 1)
        self.assertEqual(missing_events[0]["worker_slot"], "qwen4-slot-2")
        self.assertIsNone(missing_events[0]["prompt_tokens"])
        self.assertIsNone(missing_events[0]["completion_tokens"])

        # Claim JSON preserves NULL in metrics and observed breakdown in token_usage_detail
        claim = self._read_claim(run_id)
        claim_metrics = claim["metrics"]
        assert isinstance(claim_metrics, dict)
        self.assertIsNone(claim_metrics["local_prompt_tokens"])
        self.assertIsNone(claim_metrics["local_completion_tokens"])

        detail = claim["token_usage_detail"]
        assert isinstance(detail, dict)
        local_detail = detail["local"]
        self.assertEqual(local_detail["calls"], 2)
        self.assertEqual(local_detail["missing"], 1)
        self.assertEqual(local_detail["observed_prompt_tokens"], 120)
        self.assertEqual(local_detail["observed_completion_tokens"], 40)
        self.assertTrue(local_detail["partial_missing"])

    def test_cloud_partial_missing_nulls_run_tokens_and_reduces_coverage(self) -> None:
        """G2 shape: 1st cloud review has usage, 2nd lacks usage -> run cloud tokens NULL, cov < 100%."""
        snaps = self._register_task("EVAL-01")
        freeze_sha = "b" * 64

        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        review_seq = {"n": 0}

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            return GenerationResponse(
                file_edits={"src/Solver.cs": f"FIXED iter{req.iteration_no}\n"},
                prompt_tokens=100 * req.iteration_no,
                completion_tokens=25 * req.iteration_no,
                gpu_occupancy_sec=0.3,
            )

        def _review_hook(run_id: str, pr_id: str, cand: CandidateRecord) -> list[RemoteComment]:
            review_seq["n"] += 1
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            if cand.iteration_no == 1:
                body = (
                    "```yaml\n"
                    'schema_version: "v1"\n'
                    f'review_request_id: "{req_id}"\n'
                    f'target_candidate_id: "{cand.candidate_id}"\n'
                    f'target_patch_sha256: "{cand.patch_sha256}"\n'
                    'reviewer_model_id: "gemini-task-agent"\n'
                    'decision: "REQUEST_CHANGES"\n'
                    'confidence: "high"\n'
                    "findings:\n"
                    '  - severity: "major"\n'
                    '    description: "Refine solution in iteration 2."\n'
                    "unresolved_questions: []\n"
                    "token_usage:\n"
                    "  prompt_tokens: 200\n"
                    "  completion_tokens: 80\n"
                    "```\n"
                )
            else:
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
                    "```\n"
                )
            return [
                RemoteComment(
                    comment_id=f"rev-{review_seq['n']}",
                    author="gemini-task-agent",
                    body=body,
                    created_at=utc_now_iso(),
                )
            ]

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_review_hook),
        )

        run_id = "run-g2-cloud-partial"
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )
        sm.execute_run(run_id)

        # Local tokens accumulated (100+200=300, 25+50=75); cloud tokens cleared to NULL
        self.assertEqual(self._fetch_raw_token_row(run_id), (300, 75, None, None))

        # Report coverage for cloud channel must NOT be 100%
        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)
        g2_tu = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]["resources"]["token_usage"]
        self.assertEqual(g2_tu["local_prompt_tokens"]["coverage"], 1.0)
        self.assertIsNone(g2_tu["cloud_prompt_tokens"]["total"])
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["observed_count"], 0)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["missing_count"], 1)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["coverage"], 0.0)
        self.assertLess(g2_tu["cloud_prompt_tokens"]["coverage"], 1.0)

        # Audit log records token_usage_missing event for cloud channel
        events = self._read_audit_events(run_id)
        cloud_missing_events = [
            ev
            for ev in events
            if ev.get("event") == "token_usage_missing" and ev.get("channel") == "cloud"
        ]
        self.assertEqual(len(cloud_missing_events), 1)
        self.assertIsNone(cloud_missing_events[0]["prompt_tokens"])
        self.assertIsNone(cloud_missing_events[0]["completion_tokens"])

        # Claim JSON records NULL cloud metrics and partial_missing breakdown
        claim = self._read_claim(run_id)
        claim_metrics = claim["metrics"]
        assert isinstance(claim_metrics, dict)
        self.assertEqual(claim_metrics["local_prompt_tokens"], 300)
        self.assertEqual(claim_metrics["local_completion_tokens"], 75)
        self.assertIsNone(claim_metrics["cloud_prompt_tokens"])
        self.assertIsNone(claim_metrics["cloud_completion_tokens"])

        detail = claim["token_usage_detail"]
        assert isinstance(detail, dict)
        self.assertFalse(detail["local"]["partial_missing"])
        self.assertEqual(detail["cloud"]["calls"], 2)
        self.assertEqual(detail["cloud"]["missing"], 1)
        self.assertEqual(detail["cloud"]["observed_prompt_tokens"], 200)
        self.assertEqual(detail["cloud"]["observed_completion_tokens"], 80)
        self.assertTrue(detail["cloud"]["partial_missing"])

    def test_all_calls_with_usage_preserves_sum_and_partial_missing_false(self) -> None:
        """Control: when every local & cloud call reports usage, sums are persisted and partial_missing is False."""
        snaps = self._register_task("EVAL-01")
        freeze_sha = "c" * 64

        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            if req.worker_slot == "qwen4-slot-1":
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED s1\n"},
                    prompt_tokens=110,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.3,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED s2\n"},
                prompt_tokens=130,
                completion_tokens=30,
                gpu_occupancy_sec=0.3,
            )

        def _review_hook(run_id: str, pr_id: str, cand: CandidateRecord) -> list[RemoteComment]:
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
                "  completion_tokens: 90\n"
                "```\n"
            )
            return [
                RemoteComment(
                    comment_id="rev-control-1",
                    author="gemini-task-agent",
                    body=body,
                    created_at=utc_now_iso(),
                )
            ]

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs",
            snapshots_dir=snaps,
            cloud_client=cloud_client,
            hooks=RunExecutionHooks(on_review_requested=_review_hook),
        )

        run_id = "run-g4-all-usage"
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G4_MULTI_WITH_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )
        sm.execute_run(run_id)

        self.assertEqual(self._fetch_raw_token_row(run_id), (240, 50, 300, 90))

        claim = self._read_claim(run_id)
        claim_metrics = claim["metrics"]
        assert isinstance(claim_metrics, dict)
        self.assertEqual(claim_metrics["local_prompt_tokens"], 240)
        self.assertEqual(claim_metrics["local_completion_tokens"], 50)
        self.assertEqual(claim_metrics["cloud_prompt_tokens"], 300)
        self.assertEqual(claim_metrics["cloud_completion_tokens"], 90)

        detail = claim["token_usage_detail"]
        assert isinstance(detail, dict)
        self.assertEqual(detail["local"]["calls"], 2)
        self.assertEqual(detail["local"]["missing"], 0)
        self.assertEqual(detail["local"]["observed_prompt_tokens"], 240)
        self.assertEqual(detail["local"]["observed_completion_tokens"], 50)
        self.assertFalse(detail["local"]["partial_missing"])

        self.assertEqual(detail["cloud"]["calls"], 1)
        self.assertEqual(detail["cloud"]["missing"], 0)
        self.assertEqual(detail["cloud"]["observed_prompt_tokens"], 300)
        self.assertEqual(detail["cloud"]["observed_completion_tokens"], 90)
        self.assertFalse(detail["cloud"]["partial_missing"])

        events = self._read_audit_events(run_id)
        self.assertEqual(
            [ev for ev in events if ev.get("event") == "token_usage_missing"],
            [],
        )

    def test_write_scope_violation_candidate_persists_null_gate1_metrics(self) -> None:
        """Write-scope-violating candidate skips Gate 1 and stores NULL duration/peak_rss."""
        snaps = self._register_task("EVAL-01")
        freeze_sha = "d" * 64

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            if req.iteration_no == 1:
                return GenerationResponse(
                    file_edits={"tests/BasicTests.cs": "TAMPERED\n"},
                    prompt_tokens=80,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.2,
                )
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=90,
                completion_tokens=25,
                gpu_occupancy_sec=0.2,
            )

        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(_llm_handler),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / "workdirs",
            snapshots_dir=snaps,
        )

        run_id = "run-g1-write-scope-null"
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )
        sm.execute_run(run_id)

        cands = self.db.list_candidates_for_run(run_id)
        self.assertEqual(len(cands), 2)
        rejected = cands[0]
        self.assertEqual(rejected.iteration_no, 1)
        self.assertEqual(rejected.gate1_passed, 0)
        self.assertEqual(rejected.disposition, CandidateDisposition.REJECTED_BY_GATE1.value)
        self.assertIsNone(rejected.gate1_duration_sec)
        self.assertIsNone(rejected.gate1_peak_rss_mib)

        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                """
                SELECT gate1_duration_sec, gate1_peak_rss_mib
                FROM candidates WHERE candidate_id = ?
                """,
                (rejected.candidate_id,),
            ).fetchone()
            assert row is not None
            self.assertIsNone(row[0])
            self.assertIsNone(row[1])
        finally:
            conn.close()

        # Iteration 2 ran Gate 1 normally and recorded a non-None duration
        accepted = cands[1]
        self.assertEqual(accepted.gate1_passed, 1)
        self.assertIsNotNone(accepted.gate1_duration_sec)

    def test_non_cloud_arms_count_cloud_tokens_as_not_applicable(self) -> None:
        """G1/G3 cloud tokens are counted in not_applicable_count and excluded from missing/coverage."""
        self._register_task("EVAL-01")
        self._register_task("EVAL-02")
        freeze_sha = "e" * 64

        runs = [
            RunRecord(
                run_id="run-g1-1",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                local_prompt_tokens=100,
                local_completion_tokens=20,
            ),
            RunRecord(
                run_id="run-g1-2",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-02",
                arm=Arm.G1_SINGLE_NO_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                local_prompt_tokens=150,
                local_completion_tokens=30,
            ),
            RunRecord(
                run_id="run-g3-1",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G3_MULTI_NO_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                local_prompt_tokens=200,
                local_completion_tokens=40,
            ),
            RunRecord(
                run_id="run-g2-1",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                local_prompt_tokens=120,
                local_completion_tokens=25,
                cloud_prompt_tokens=None,
                cloud_completion_tokens=None,
            ),
        ]
        for r in runs:
            self.db.create_run(r)

        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)

        for arm_val, expected_na in (
            (Arm.G1_SINGLE_NO_CLOUD.value, 2),
            (Arm.G3_MULTI_NO_CLOUD.value, 1),
        ):
            tu = report["arms"][arm_val]["resources"]["token_usage"]
            for key in ("cloud_prompt_tokens", "cloud_completion_tokens"):
                self.assertEqual(tu[key]["not_applicable_count"], expected_na)
                self.assertEqual(tu[key]["missing_count"], 0)
                self.assertEqual(tu[key]["observed_count"], 0)
                self.assertEqual(tu[key]["denominator"], 0)
                self.assertIsNone(tu[key]["coverage"])
                self.assertIsNone(tu[key]["total"])
            for key in ("local_prompt_tokens", "local_completion_tokens"):
                self.assertEqual(tu[key]["not_applicable_count"], 0)
                self.assertEqual(tu[key]["missing_count"], 0)
                self.assertEqual(tu[key]["coverage"], 1.0)

        # Cloud-enabled arm (G2) still counts NULL cloud tokens as missing
        g2_tu = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]["resources"]["token_usage"]
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["not_applicable_count"], 0)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["missing_count"], 1)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["denominator"], 1)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["coverage"], 0.0)

        md = render_markdown_report(report)
        self.assertIn("not applicable (N/A) and excluded from coverage", md)


if __name__ == "__main__":
    unittest.main()
