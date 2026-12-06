"""CG-06B tests: NULL token persistence (missing vs observed 0) and real-DB report aggregation."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    InMemoryMockTransport,
    RemoteComment,
    parse_structured_review_yaml,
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
    StrataHTTPClient,
)
from orchestrator.models import (
    Arm,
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


class _FakeHTTPResponse(io.BytesIO):
    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


class TestCG06BTokenNullPersistence(unittest.TestCase):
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

    def test_schema_and_db_persist_null_vs_observed_zero_and_positive(self) -> None:
        self._register_task("EVAL-01")
        freeze_sha = "1" * 64

        # 1. Missing token usage (defaults) -> SQL NULL in all 4 token columns
        self.db.create_run(
            RunRecord(
                run_id="run-missing",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
            )
        )
        self.assertEqual(self._fetch_raw_token_row("run-missing"), (None, None, None, None))
        rec_missing = self.db.get_run("run-missing")
        assert rec_missing is not None
        self.assertIsNone(rec_missing.local_prompt_tokens)
        self.assertIsNone(rec_missing.local_completion_tokens)
        self.assertIsNone(rec_missing.cloud_prompt_tokens)
        self.assertIsNone(rec_missing.cloud_completion_tokens)

        # 2. Observed 0 -> SQL 0 (NOT NULL)
        self.db.create_run(
            RunRecord(
                run_id="run-zero",
                experiment_freeze_sha256=freeze_sha,
                task_id="EVAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.COMPLETED_AGENT_PHASE.value,
                local_prompt_tokens=0,
                local_completion_tokens=0,
                cloud_prompt_tokens=0,
                cloud_completion_tokens=0,
            )
        )
        self.assertEqual(self._fetch_raw_token_row("run-zero"), (0, 0, 0, 0))
        rec_zero = self.db.get_run("run-zero")
        assert rec_zero is not None
        self.assertEqual(rec_zero.local_prompt_tokens, 0)
        self.assertEqual(rec_zero.local_completion_tokens, 0)
        self.assertEqual(rec_zero.cloud_prompt_tokens, 0)
        self.assertEqual(rec_zero.cloud_completion_tokens, 0)

        # 3. Updating a NULL run with observed 0 writes 0 while omitted columns stay NULL
        self.db.update_run_state(
            "run-missing",
            state=RunState.COMPLETED_AGENT_PHASE.value,
            local_prompt_tokens=0,
            cloud_completion_tokens=42,
        )
        self.assertEqual(self._fetch_raw_token_row("run-missing"), (0, None, None, 42))

    def test_parse_structured_review_yaml_token_usage_null_vs_zero(self) -> None:
        base_yaml = (
            "```yaml\n"
            "schema_version: \"v1\"\n"
            "review_request_id: \"0123456789abcdef01234567\"\n"
            "target_candidate_id: \"cand-1\"\n"
            "target_patch_sha256: \"" + ("a" * 64) + "\"\n"
            "reviewer_model_id: \"gemini-task-agent\"\n"
            "decision: \"APPROVE\"\n"
            "confidence: \"high\"\n"
            "findings: []\n"
            "unresolved_questions: []\n"
        )

        # Missing token_usage block
        parsed_missing = parse_structured_review_yaml(base_yaml + "```\n")
        self.assertFalse(parsed_missing.token_usage_available)
        self.assertIsNone(parsed_missing.prompt_tokens)
        self.assertIsNone(parsed_missing.completion_tokens)

        # Explicit null token_usage fields
        parsed_null = parse_structured_review_yaml(
            base_yaml + "token_usage:\n  prompt_tokens: null\n  completion_tokens: null\n```\n"
        )
        self.assertFalse(parsed_null.token_usage_available)
        self.assertIsNone(parsed_null.prompt_tokens)
        self.assertIsNone(parsed_null.completion_tokens)

        # Observed 0
        parsed_zero = parse_structured_review_yaml(
            base_yaml + "token_usage:\n  prompt_tokens: 0\n  completion_tokens: 0\n```\n"
        )
        self.assertTrue(parsed_zero.token_usage_available)
        self.assertEqual(parsed_zero.prompt_tokens, 0)
        self.assertEqual(parsed_zero.completion_tokens, 0)

        # Partial token_usage (completion missing remains None, not 0)
        parsed_partial = parse_structured_review_yaml(
            base_yaml + "token_usage:\n  prompt_tokens: 123\n```\n"
        )
        self.assertTrue(parsed_partial.token_usage_available)
        self.assertEqual(parsed_partial.prompt_tokens, 123)
        self.assertIsNone(parsed_partial.completion_tokens)

    def test_strata_http_client_missing_vs_zero_usage(self) -> None:
        client = StrataHTTPClient(endpoint="http://127.0.0.1:8080/v1/chat/completions")
        req = GenerationRequest(
            run_id="run-1",
            task_id="EVAL-01",
            iteration_no=1,
            worker_slot="qwen4-slot-1",
            spec_text="Fix it",
        )
        inner_content = json.dumps({"file_edits": {"src/Solver.cs": "FIXED\n"}})

        # 1. Missing usage key -> None
        body_missing = json.dumps(
            {"choices": [{"message": {"content": inner_content}}]}
        ).encode("utf-8")
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(body_missing)):
            res_missing = client.generate(req)
        self.assertIsNone(res_missing.prompt_tokens)
        self.assertIsNone(res_missing.completion_tokens)

        # 2. Observed 0 -> 0
        body_zero = json.dumps(
            {
                "choices": [{"message": {"content": inner_content}}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            }
        ).encode("utf-8")
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(body_zero)):
            res_zero = client.generate(req)
        self.assertEqual(res_zero.prompt_tokens, 0)
        self.assertEqual(res_zero.completion_tokens, 0)

        # 3. Positive values -> preserved
        body_pos = json.dumps(
            {
                "choices": [{"message": {"content": inner_content}}],
                "usage": {"prompt_tokens": 250, "completion_tokens": 75},
            }
        ).encode("utf-8")
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(body_pos)):
            res_pos = client.generate(req)
        self.assertEqual(res_pos.prompt_tokens, 250)
        self.assertEqual(res_pos.completion_tokens, 75)

    def test_state_machine_persists_null_vs_zero_and_report_distinguishes_via_real_db(self) -> None:
        snaps = self._register_task("EVAL-01")
        self._register_task("EVAL-02")
        self._register_task("EVAL-03")
        freeze_sha = "f" * 64

        transport = InMemoryMockTransport()
        cloud_client = CloudReviewClient(self.db, transport, self.sync.ledger_repo_dir)
        review_seq = {"n": 0}

        def _llm_handler(req: GenerationRequest) -> GenerationResponse:
            if req.run_id == "run-g2-missing":
                # Local tokens unavailable (None)
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n"},
                    gpu_occupancy_sec=0.5,
                )
            if req.run_id in ("run-g2-zero", "run-g1-zero"):
                # Local tokens explicitly observed as 0
                return GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n"},
                    prompt_tokens=0,
                    completion_tokens=0,
                    gpu_occupancy_sec=0.5,
                )
            # run-g2-local-only: local tokens observed, cloud tokens unavailable
            return GenerationResponse(
                file_edits={"src/Solver.cs": "FIXED\n"},
                prompt_tokens=300,
                completion_tokens=50,
                gpu_occupancy_sec=0.5,
            )

        def _review_hook(run_id: str, pr_id: str, cand: CandidateRecord) -> list[RemoteComment]:
            review_seq["n"] += 1
            req_id = compute_idem_key(
                run_id,
                "POST_REVIEW_REQUEST",
                f"{cand.candidate_id}:{cand.patch_sha256[:12]}:iter-{cand.iteration_no}",
            )
            usage_block = ""
            if run_id == "run-g2-zero":
                usage_block = "token_usage:\n  prompt_tokens: 0\n  completion_tokens: 0\n"
            body = (
                "```yaml\n"
                "schema_version: \"v1\"\n"
                f"review_request_id: \"{req_id}\"\n"
                f"target_candidate_id: \"{cand.candidate_id}\"\n"
                f"target_patch_sha256: \"{cand.patch_sha256}\"\n"
                "reviewer_model_id: \"gemini-task-agent\"\n"
                "decision: \"APPROVE\"\n"
                "confidence: \"high\"\n"
                "findings: []\n"
                "unresolved_questions: []\n"
                f"{usage_block}"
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

        runs_to_create = [
            ("run-g2-missing", "EVAL-01", Arm.G2_SINGLE_WITH_CLOUD.value),
            ("run-g2-zero", "EVAL-02", Arm.G2_SINGLE_WITH_CLOUD.value),
            ("run-g2-local-only", "EVAL-03", Arm.G2_SINGLE_WITH_CLOUD.value),
            ("run-g1-zero", "EVAL-01", Arm.G1_SINGLE_NO_CLOUD.value),
        ]
        for run_id, task_id, arm_val in runs_to_create:
            self.db.create_run(
                RunRecord(
                    run_id=run_id,
                    experiment_freeze_sha256=freeze_sha,
                    task_id=task_id,
                    arm=arm_val,
                    state=RunState.QUEUED.value,
                )
            )
            sm.execute_run(run_id)

        # Verify raw SQLite columns distinguish NULL vs observed 0 vs positive
        self.assertEqual(self._fetch_raw_token_row("run-g2-missing"), (None, None, None, None))
        self.assertEqual(self._fetch_raw_token_row("run-g2-zero"), (0, 0, 0, 0))
        self.assertEqual(self._fetch_raw_token_row("run-g2-local-only"), (300, 50, None, None))
        self.assertEqual(self._fetch_raw_token_row("run-g1-zero"), (0, 0, None, None))

        # Verify claim JSON also preserves null vs 0
        claim_missing = json.loads(
            (self.sync.ledger_repo_dir / "claims" / "run-g2-missing.json").read_text(encoding="utf-8")
        )
        self.assertIsNone(claim_missing["metrics"]["local_prompt_tokens"])
        self.assertIsNone(claim_missing["metrics"]["local_completion_tokens"])
        self.assertIsNone(claim_missing["metrics"]["cloud_prompt_tokens"])
        self.assertIsNone(claim_missing["metrics"]["cloud_completion_tokens"])

        claim_zero = json.loads(
            (self.sync.ledger_repo_dir / "claims" / "run-g2-zero.json").read_text(encoding="utf-8")
        )
        self.assertEqual(claim_zero["metrics"]["local_prompt_tokens"], 0)
        self.assertEqual(claim_zero["metrics"]["local_completion_tokens"], 0)
        self.assertEqual(claim_zero["metrics"]["cloud_prompt_tokens"], 0)
        self.assertEqual(claim_zero["metrics"]["cloud_completion_tokens"], 0)

        # Aggregate directly from the real SQLite DB via report_generator
        report = compute_split_report(self.db, "evaluation", freeze_sha256=freeze_sha)

        g2_tu = report["arms"][Arm.G2_SINGLE_WITH_CLOUD.value]["resources"]["token_usage"]
        # G2 local: 1 missing (NULL) + 1 observed 0 + 1 observed 300/50
        self.assertEqual(g2_tu["local_prompt_tokens"]["total"], 300)
        self.assertEqual(g2_tu["local_prompt_tokens"]["mean"], 150.0)
        self.assertEqual(g2_tu["local_prompt_tokens"]["observed_count"], 2)
        self.assertEqual(g2_tu["local_prompt_tokens"]["missing_count"], 1)
        self.assertEqual(g2_tu["local_prompt_tokens"]["denominator"], 3)
        self.assertEqual(g2_tu["local_prompt_tokens"]["coverage"], round(2 / 3, 4))

        self.assertEqual(g2_tu["local_completion_tokens"]["total"], 50)
        self.assertEqual(g2_tu["local_completion_tokens"]["observed_count"], 2)
        self.assertEqual(g2_tu["local_completion_tokens"]["missing_count"], 1)

        # G2 cloud: 2 missing (NULL) + 1 observed 0 -> total=0, coverage=1/3 (missing counted in coverage!)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["total"], 0)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["mean"], 0.0)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["observed_count"], 1)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["missing_count"], 2)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["denominator"], 3)
        self.assertEqual(g2_tu["cloud_prompt_tokens"]["coverage"], round(1 / 3, 4))

        self.assertEqual(g2_tu["cloud_completion_tokens"]["total"], 0)
        self.assertEqual(g2_tu["cloud_completion_tokens"]["observed_count"], 1)
        self.assertEqual(g2_tu["cloud_completion_tokens"]["missing_count"], 2)
        self.assertEqual(g2_tu["cloud_completion_tokens"]["coverage"], round(1 / 3, 4))

        # G1: local observed 0 (cov 1.0), cloud not applicable (N/A, excluded from missing/coverage)
        g1_tu = report["arms"][Arm.G1_SINGLE_NO_CLOUD.value]["resources"]["token_usage"]
        self.assertEqual(g1_tu["local_prompt_tokens"]["total"], 0)
        self.assertEqual(g1_tu["local_prompt_tokens"]["observed_count"], 1)
        self.assertEqual(g1_tu["local_prompt_tokens"]["missing_count"], 0)
        self.assertEqual(g1_tu["local_prompt_tokens"]["coverage"], 1.0)

        self.assertIsNone(g1_tu["cloud_prompt_tokens"]["total"])
        self.assertIsNone(g1_tu["cloud_prompt_tokens"]["mean"])
        self.assertEqual(g1_tu["cloud_prompt_tokens"]["observed_count"], 0)
        self.assertEqual(g1_tu["cloud_prompt_tokens"]["missing_count"], 0)
        self.assertEqual(g1_tu["cloud_prompt_tokens"]["not_applicable_count"], 1)
        self.assertEqual(g1_tu["cloud_prompt_tokens"]["denominator"], 0)
        self.assertIsNone(g1_tu["cloud_prompt_tokens"]["coverage"])

        # Markdown report visibly distinguishes observed 0 from NULL/N/A
        md = render_markdown_report(report)
        self.assertIn("0/0 (cov 100.0%/100.0%)", md)
        self.assertIn("NULL/NULL (cov N/A/N/A)", md)


if __name__ == "__main__":
    unittest.main()
