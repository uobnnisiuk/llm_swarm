"""Step 3 tests: patch hash binding (AT-11) & idempotent cloud review operations (AT-12)."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    GitHubCLITransport,
    InMemoryMockTransport,
    RemoteComment,
    parse_structured_review_yaml,
)
from orchestrator.config import ProductionInterferenceError
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.idempotency import TransientExternalError, compute_idem_key
from orchestrator.models import (
    CandidateDisposition,
    CandidateRecord,
    Gate2Decision,
    RunRecord,
    TaskRecord,
)


DEFAULT_TEST_REVIEW_REQUEST_ID = "a" * 24


def _make_review_yaml(
    candidate_id: str,
    patch_sha: str,
    decision: str = "APPROVE",
    *,
    review_request_id: str = DEFAULT_TEST_REVIEW_REQUEST_ID,
) -> str:
    return f"""Here is my independent review:

```yaml
schema_version: "v1"
target_candidate_id: "{candidate_id}"
target_patch_sha256: "{patch_sha}"
reviewer_model_id: "gemini-task-agent"
review_request_id: "{review_request_id}"
decision: "{decision}"
confidence: "high"
findings:
  - severity: "minor"
    file: "src/FootprintSim/Solver.cs"
    line: 12
    category: "clarity"
    description: "Looks minimal and faithful to spec"
unresolved_questions: []
```
"""


class TestStep3IdempotencyAndCloudReview(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "swarm.db")
        self.db.initialize()
        self.ledger_dir = self.base / "ledger_repo"
        self.ledger_dir.mkdir()
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-01",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path="specs/CAL-01.md",
                gate1_profile_path="config/gate1_profiles/CAL-01.yaml",
                hidden_eval_dir="hidden_assets/calibration/CAL-01",
            )
        )
        self.db.create_run(
            RunRecord(
                run_id="run-cal01-g4-001",
                experiment_freeze_sha256="f" * 64,
                task_id="CAL-01",
                arm="G4_MULTI_WITH_CLOUD",
                state="GATE2_REVIEWING",
                started_at=utc_now_iso(),
            )
        )
        self.patch_v1 = "diff --git a/src/A.cs b/src/A.cs\n+v1\n"
        self.sha_v1 = hashlib.sha256(self.patch_v1.encode()).hexdigest()
        self.patch_v2 = "diff --git a/src/A.cs b/src/A.cs\n+v2\n"
        self.sha_v2 = hashlib.sha256(self.patch_v2.encode()).hexdigest()

        self.cand_v2 = CandidateRecord(
            candidate_id="cand-cal01-g4-iter2-s1",
            run_id="run-cal01-g4-001",
            iteration_no=2,
            worker_slot="qwen4-slot-1",
            patch_path="patches/cand-cal01-g4-iter2-s1.patch",
            patch_sha256=self.sha_v2,
            gate1_passed=1,
            gate1_duration_sec=12.4,
            gate1_peak_rss_mib=512.0,
            gate2_decision=Gate2Decision.PENDING.value,
            disposition=CandidateDisposition.PENDING_GATE2.value,
            rejection_reason=None,
            created_at=utc_now_iso(),
        )
        self.db.insert_candidate(self.cand_v2)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_at11_stale_patch_hash_approval_is_invalidated(self) -> None:
        transport = InMemoryMockTransport()
        client = CloudReviewClient(self.db, transport, self.ledger_dir)

        # Reviewer submits APPROVE referencing old v1 hash for v2 candidate
        stale_comment = RemoteComment(
            comment_id="rev-stale-1",
            author="gemini-task-agent",
            body=_make_review_yaml(self.cand_v2.candidate_id, self.sha_v1, "APPROVE"),
            created_at=utc_now_iso(),
        )
        outcome = client.evaluate_review_comment(
            run_id="run-cal01-g4-001",
            candidate=self.cand_v2,
            comment=stale_comment,
            wait_time_sec=42.5,
            expected_review_request_id=DEFAULT_TEST_REVIEW_REQUEST_ID,
        )

        self.assertEqual(outcome.gate2_decision, Gate2Decision.STALE_HASH)
        self.assertFalse(outcome.is_hash_valid)
        self.assertTrue(outcome.requires_rereview)

        # Verify SQLite state matches AT-11 acceptance criteria
        updated_cand = self.db.get_candidate(self.cand_v2.candidate_id)
        self.assertEqual(updated_cand.gate2_decision, "STALE_HASH")
        reviews = self.db.list_cloud_reviews(self.cand_v2.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 0)
        self.assertEqual(reviews[0].reviewed_patch_sha256, self.sha_v1)

        # Now fresh review matching v2 hash succeeds
        fresh_comment = RemoteComment(
            comment_id="rev-fresh-2",
            author="gemini-task-agent",
            body=_make_review_yaml(self.cand_v2.candidate_id, self.sha_v2, "APPROVE"),
            created_at=utc_now_iso(),
        )
        ok_outcome = client.evaluate_review_comment(
            run_id="run-cal01-g4-001",
            candidate=self.cand_v2,
            comment=fresh_comment,
            wait_time_sec=30.0,
            expected_review_request_id=DEFAULT_TEST_REVIEW_REQUEST_ID,
        )
        self.assertEqual(ok_outcome.gate2_decision, Gate2Decision.APPROVED)
        self.assertTrue(ok_outcome.is_hash_valid)
        self.assertEqual(
            self.db.get_candidate(self.cand_v2.candidate_id).gate2_decision,
            "APPROVED",
        )

    def test_at12_crash_after_remote_post_idempotency_no_duplicate(self) -> None:
        transport = InMemoryMockTransport()
        client = CloudReviewClient(self.db, transport, self.ledger_dir)

        # Simulate crash immediately after PR creation on remote (before local COMMIT)
        transport.fail_after_create_pr_once = True
        with self.assertRaises(TransientExternalError):
            client.ensure_review_pr(
                run_id="run-cal01-g4-001",
                task_id="CAL-01",
                candidate=self.cand_v2,
                spec_summary="Anonymized task specification",
                head_branch="swarm/run-cal01-g4-001",
            )
        # Exactly 1 PR exists remotely, status locally is still PENDING
        self.assertEqual(len(transport.prs), 1)
        pr_idem_key = compute_idem_key("run-cal01-g4-001", "CREATE_PR", "pr:run-cal01-g4-001")
        self.assertEqual(self.db.get_external_op(pr_idem_key)["status"], "PENDING")

        # Retry #2 after crash: Check-Before-Act detects existing PR -> NO duplicate created!
        pr_id_retry1 = client.ensure_review_pr(
            run_id="run-cal01-g4-001",
            task_id="CAL-01",
            candidate=self.cand_v2,
            spec_summary="Anonymized task specification",
            head_branch="swarm/run-cal01-g4-001",
        )
        # Retry #3 (already COMMITTED): returns same PR ID, still only 1 PR
        pr_id_retry2 = client.ensure_review_pr(
            run_id="run-cal01-g4-001",
            task_id="CAL-01",
            candidate=self.cand_v2,
            spec_summary="Anonymized task specification",
            head_branch="swarm/run-cal01-g4-001",
        )
        self.assertEqual(pr_id_retry1, "1")
        self.assertEqual(pr_id_retry2, "1")
        self.assertEqual(len(transport.prs), 1)

        attempts = self.db.list_op_attempts(pr_idem_key)
        self.assertEqual([a["attempt_no"] for a in attempts], [1, 2])
        self.assertEqual(attempts[0]["outcome"], "TRANSIENT_ERROR")
        self.assertEqual(attempts[1]["outcome"], "DUPLICATE_DETECTED")

        # Same crash-after-post test for review request comment
        transport.fail_after_post_comment_once = True
        with self.assertRaises(TransientExternalError):
            client.post_review_request(
                run_id="run-cal01-g4-001",
                pr_id="1",
                candidate=self.cand_v2,
                patch_text=self.patch_v2,
            )
        self.assertEqual(len(transport.list_comments("1")), 1)

        cid = client.post_review_request(
            run_id="run-cal01-g4-001",
            pr_id="1",
            candidate=self.cand_v2,
            patch_text=self.patch_v2,
        )
        self.assertEqual(cid, "rc-1")
        self.assertEqual(len(transport.list_comments("1")), 1)
        cmt_idem_key = compute_idem_key(
            "run-cal01-g4-001",
            "POST_REVIEW_REQUEST",
            f"{self.cand_v2.candidate_id}:{self.sha_v2[:12]}:initial_review",
        )
        cmt_attempts = self.db.list_op_attempts(cmt_idem_key)
        self.assertEqual([a["attempt_no"] for a in cmt_attempts], [1, 2])
        self.assertEqual(cmt_attempts[1]["outcome"], "DUPLICATE_DETECTED")

    def test_malformed_yaml_and_production_repo_guard(self) -> None:
        transport = InMemoryMockTransport()
        client = CloudReviewClient(self.db, transport, self.ledger_dir)
        bad = RemoteComment(
            comment_id="bad-1",
            author="gemini-task-agent",
            body="Looks good to me! Ship it!",
            created_at=utc_now_iso(),
        )
        outcome = client.evaluate_review_comment(
            run_id="run-cal01-g4-001",
            candidate=self.cand_v2,
            comment=bad,
        )
        self.assertEqual(outcome.gate2_decision, Gate2Decision.ERROR)
        self.assertIsNotNone(outcome.format_error)

        with self.assertRaises(ProductionInterferenceError):
            GitHubCLITransport("uobnnisiuk/footprint-sim")

        parsed = parse_structured_review_yaml(
            _make_review_yaml(self.cand_v2.candidate_id, self.sha_v2, "REQUEST_CHANGES")
        )
        self.assertEqual(parsed.decision, "REQUEST_CHANGES")


if __name__ == "__main__":
    unittest.main()
