"""Residual regression tests for CG-03 (clean-tree Gate 1) and CG-04 (strict review YAML & binding)."""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    InMemoryMockTransport,
    RemoteComment,
    ReviewFormatError,
    parse_structured_review_yaml,
)
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner, extract_candidate_patch
from orchestrator.idempotency import compute_idem_key
from orchestrator.models import (
    CandidateDisposition,
    CandidateRecord,
    Gate2Decision,
    RunRecord,
    TaskRecord,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
VALID_REQ_ID = "a" * 24
OTHER_REQ_ID = "b" * 24


def _make_review_yaml(
    *,
    candidate_id: str = "cand-1",
    patch_sha: str | None = None,
    reviewer_model_id: str = "gemini-task-agent",
    review_request_id: str | None = VALID_REQ_ID,
    decision: str = "APPROVE",
    confidence: str = "high",
    findings: list[dict[str, Any]] | None = None,
    token_usage: dict[str, Any] | None = None,
    evidence: Any = None,
) -> str:
    payload: dict[str, Any] = {
        "schema_version": "v1",
        "target_candidate_id": candidate_id,
        "target_patch_sha256": patch_sha if patch_sha is not None else "c" * 64,
        "reviewer_model_id": reviewer_model_id,
        "decision": decision,
        "confidence": confidence,
        "findings": findings if findings is not None else [],
        "unresolved_questions": [],
    }
    if review_request_id is not None:
        payload["review_request_id"] = review_request_id
    if token_usage is not None:
        payload["token_usage"] = token_usage
    if evidence is not None:
        payload["evidence"] = evidence
    dumped = yaml.safe_dump(payload, sort_keys=False)
    return f"Review summary:\n\n```yaml\n{dumped}```\n"


class TestCG03CleanTreeGate1(unittest.TestCase):
    """CG-03: Gate 1 must execute against a clean tree reconstructed from base + saved patch."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.runner = Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _init_isolated_repo(self, name: str) -> tuple[Path, str]:
        repo = self.base / name
        repo.mkdir(parents=True, exist_ok=True)
        (repo / ".gitignore").write_text("src/ignored.cs\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "tracked.cs").write_text("BUGGY\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(repo), "init", "-b", "main"],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "t@localhost"], check=True
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "base"],
            check=True,
            capture_output=True,
        )
        base_sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return repo, base_sha

    def _write_profile(self, name: str, steps: list[dict[str, str]]) -> Path:
        profile_path = self.base / f"{name}_profile.yaml"
        profile_path.write_text(
            yaml.safe_dump(
                {
                    "task_id": name,
                    "environment": {},
                    "container_options": {"network": "none", "memory_limit_gib": 6.0},
                    "steps": steps,
                }
            ),
            encoding="utf-8",
        )
        return profile_path

    def test_cg03_counterexample_ignored_file_dependency_fails_gate1(self) -> None:
        """Step depending on gitignored file must FAIL Gate 1 because saved patch is empty."""
        repo, base_sha = self._init_isolated_repo("repo_ignored_dep")
        (repo / "src" / "ignored.cs").write_text("FIXED\n", encoding="utf-8")
        profile_path = self._write_profile(
            "ignored_dep",
            [{"name": "check_ignored", "command": "grep -q FIXED src/ignored.cs"}],
        )

        patch_text, _ = extract_candidate_patch(repo, base_sha=base_sha)
        self.assertEqual(patch_text, "")

        res = self.runner.run(repo, profile_path, base_sha=base_sha)
        self.assertFalse(res.passed)
        self.assertIsNone(res.protected_violation)
        self.assertEqual(res.failed_step, "check_ignored")
        self.assertIn("src/ignored.cs", res.non_reproduced_paths)

    def test_cg03_tracked_edit_and_non_ignored_new_file_pass_cleanly(self) -> None:
        """Tracked file edit + non-ignored new file reproduce cleanly: PASS and non_reproduced_paths empty."""
        repo, base_sha = self._init_isolated_repo("repo_reproduced")
        (repo / "src" / "tracked.cs").write_text("FIXED\n", encoding="utf-8")
        (repo / "src" / "new_helper.cs").write_text("HELPER_OK\n", encoding="utf-8")
        profile_path = self._write_profile(
            "reproduced",
            [
                {"name": "check_tracked", "command": "grep -q FIXED src/tracked.cs"},
                {"name": "check_helper", "command": "grep -q HELPER_OK src/new_helper.cs"},
            ],
        )

        res = self.runner.run(repo, profile_path, base_sha=base_sha)
        self.assertTrue(res.passed, res.error_summary)
        self.assertEqual(res.non_reproduced_paths, [])

    def test_cg03_unrelated_ignored_file_passes_and_records_non_reproduced_path(self) -> None:
        """Unrelated ignored file does not fail Gate 1, but is recorded in non_reproduced_paths."""
        repo, base_sha = self._init_isolated_repo("repo_unrelated_ignored")
        (repo / "src" / "tracked.cs").write_text("FIXED\n", encoding="utf-8")
        (repo / "src" / "ignored.cs").write_text("SCRATCH_ONLY\n", encoding="utf-8")
        profile_path = self._write_profile(
            "unrelated_ignored",
            [{"name": "check_tracked", "command": "grep -q FIXED src/tracked.cs"}],
        )

        res = self.runner.run(repo, profile_path, base_sha=base_sha)
        self.assertTrue(res.passed, res.error_summary)
        self.assertEqual(res.non_reproduced_paths, ["src/ignored.cs"])


class TestCG04ParserResiduals(unittest.TestCase):
    """CG-04 unit tests for strict YAML parsing, findings schema, token_usage, and request ID."""

    def test_rejects_duplicate_keys_yaml(self) -> None:
        body = (
            "```yaml\n"
            'schema_version: "v1"\n'
            'target_candidate_id: "cand-1"\n'
            f'target_patch_sha256: "{"c" * 64}"\n'
            'reviewer_model_id: "gemini-task-agent"\n'
            f'review_request_id: "{VALID_REQ_ID}"\n'
            "decision: REQUEST_CHANGES\n"
            "decision: APPROVE\n"
            'confidence: "high"\n'
            "findings: []\n"
            "unresolved_questions: []\n"
            "```\n"
        )
        with self.assertRaises(ReviewFormatError):
            parse_structured_review_yaml(body)

    def test_rejects_multi_document_yaml(self) -> None:
        body = (
            "```yaml\n"
            "---\n"
            'schema_version: "v1"\n'
            'target_candidate_id: "cand-1"\n'
            f'target_patch_sha256: "{"c" * 64}"\n'
            'reviewer_model_id: "gemini-task-agent"\n'
            f'review_request_id: "{VALID_REQ_ID}"\n'
            'decision: "APPROVE"\n'
            'confidence: "high"\n'
            "---\n"
            'decision: "REQUEST_CHANGES"\n'
            "```\n"
        )
        with self.assertRaises(ReviewFormatError):
            parse_structured_review_yaml(body)

    def test_rejects_multiple_yaml_fences(self) -> None:
        one = _make_review_yaml(decision="REQUEST_CHANGES")
        two = _make_review_yaml(decision="APPROVE")
        with self.assertRaises(ReviewFormatError):
            parse_structured_review_yaml(one + "\n" + two)

    def test_rejects_negative_and_float_token_usage(self) -> None:
        bad_usages = [
            {"prompt_tokens": -7, "completion_tokens": 1.9},
            {"prompt_tokens": -1, "completion_tokens": 10},
            {"prompt_tokens": 10, "completion_tokens": 1.9},
            {"prompt_tokens": "100", "completion_tokens": 10},
            {"prompt_tokens": True, "completion_tokens": 10},
        ]
        for usage in bad_usages:
            with self.subTest(token_usage=usage):
                body = _make_review_yaml(token_usage=usage)
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)

        # Valid zero and omitted token_usage remain accepted
        parsed_zero = parse_structured_review_yaml(
            _make_review_yaml(token_usage={"prompt_tokens": 0, "completion_tokens": 0})
        )
        self.assertEqual(parsed_zero.prompt_tokens, 0)
        self.assertEqual(parsed_zero.completion_tokens, 0)
        self.assertTrue(parsed_zero.token_usage_available)

        parsed_none = parse_structured_review_yaml(_make_review_yaml(token_usage=None))
        self.assertIsNone(parsed_none.prompt_tokens)
        self.assertIsNone(parsed_none.completion_tokens)
        self.assertFalse(parsed_none.token_usage_available)

    def test_rejects_findings_missing_required_fields_or_invalid_values(self) -> None:
        bad_findings_cases = [
            [{"description": "missing severity"}],
            [{"severity": "minor"}],
            [{"severity": "minor", "description": "   "}],
            [{"severity": "blocker", "description": "invalid severity"}],
            [{"severity": "minor", "description": "ok", "counterexample_or_evidence": ""}],
            [{"severity": "minor", "description": "ok", "counterexample_or_evidence": "   "}],
        ]
        for findings in bad_findings_cases:
            with self.subTest(findings=findings):
                body = _make_review_yaml(decision="REQUEST_CHANGES", findings=findings)
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)

    def test_rejects_approve_with_critical_or_major_finding(self) -> None:
        for sev in ("critical", "major"):
            with self.subTest(severity=sev):
                body = _make_review_yaml(
                    decision="APPROVE",
                    findings=[
                        {
                            "severity": sev,
                            "description": "Unresolved: patch breaks invariant",
                            "counterexample_or_evidence": "repro A",
                        }
                    ],
                )
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)

    def test_accepts_approve_with_minor_finding(self) -> None:
        body = _make_review_yaml(
            decision="APPROVE",
            findings=[{"severity": "minor", "description": "Nitpick on naming"}],
        )
        parsed = parse_structured_review_yaml(body)
        self.assertEqual(parsed.decision, "APPROVE")
        self.assertEqual(len(parsed.findings), 1)
        self.assertEqual(parsed.findings[0]["severity"], "minor")

    def test_accepts_request_changes_with_critical_finding(self) -> None:
        body = _make_review_yaml(
            decision="REQUEST_CHANGES",
            findings=[
                {
                    "severity": "critical",
                    "description": "Unresolved: patch breaks invariant",
                    "counterexample_or_evidence": "repro A",
                }
            ],
        )
        parsed = parse_structured_review_yaml(body)
        self.assertEqual(parsed.decision, "REQUEST_CHANGES")
        self.assertEqual(len(parsed.findings), 1)
        self.assertEqual(parsed.findings[0]["severity"], "critical")

    def test_rejects_missing_or_malformed_review_request_id(self) -> None:
        for bad_id in (None, "", "abc123", "z" * 24, f"{VALID_REQ_ID} ", f"{VALID_REQ_ID}0"):
            with self.subTest(review_request_id=bad_id):
                body = _make_review_yaml(review_request_id=bad_id)
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)


class TestCG04EvaluateResiduals(unittest.TestCase):
    """CG-04 evaluate_review_comment tests for review_request_id binding and contradictory APPROVE."""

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
        self.run_id = "run-cg04-eval-001"
        self.db.create_run(
            RunRecord(
                run_id=self.run_id,
                experiment_freeze_sha256="f" * 64,
                task_id="CAL-01",
                arm="G2_SINGLE_WITH_CLOUD",
                state="GATE2_REVIEWING",
                started_at=utc_now_iso(),
            )
        )
        self.patch_text = "diff --git a/src/A.cs b/src/A.cs\n+FIXED\n"
        self.patch_sha = hashlib.sha256(self.patch_text.encode("utf-8")).hexdigest()
        self.cand = CandidateRecord(
            candidate_id="cand-cg04-i1-s1",
            run_id=self.run_id,
            iteration_no=1,
            worker_slot="qwen4-slot-1",
            patch_path="patches/cand-cg04-i1-s1.patch",
            patch_sha256=self.patch_sha,
            gate1_passed=1,
            gate1_duration_sec=1.0,
            gate1_peak_rss_mib=64.0,
            gate2_decision=Gate2Decision.PENDING.value,
            disposition=CandidateDisposition.PENDING_GATE2.value,
            rejection_reason=None,
            created_at=utc_now_iso(),
        )
        self.db.insert_candidate(self.cand)
        self.transport = InMemoryMockTransport()
        self.client = CloudReviewClient(
            self.db,
            self.transport,
            self.ledger_dir,
            reviewer_allowlist={"gemini-task-agent": "gemini-task-agent"},
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_mismatched_review_request_id_returns_stale_hash_and_records_invalid(self) -> None:
        comment = RemoteComment(
            comment_id="rev-mismatch-req",
            author="gemini-task-agent",
            body=_make_review_yaml(
                candidate_id=self.cand.candidate_id,
                patch_sha=self.patch_sha,
                review_request_id=VALID_REQ_ID,
                decision="APPROVE",
            ),
            created_at=utc_now_iso(),
        )
        outcome = self.client.evaluate_review_comment(
            run_id=self.run_id,
            candidate=self.cand,
            comment=comment,
            expected_review_request_id=OTHER_REQ_ID,
        )
        self.assertEqual(outcome.gate2_decision, Gate2Decision.STALE_HASH)
        self.assertFalse(outcome.is_hash_valid)
        self.assertTrue(outcome.requires_rereview)
        reviews = self.db.list_cloud_reviews(self.cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 0)
        self.assertTrue((self.ledger_dir / reviews[0].raw_review_path).is_file())

    def test_matching_review_request_id_returns_approved(self) -> None:
        comment = RemoteComment(
            comment_id="rev-match-req",
            author="gemini-task-agent",
            body=_make_review_yaml(
                candidate_id=self.cand.candidate_id,
                patch_sha=self.patch_sha,
                review_request_id=OTHER_REQ_ID,
                decision="APPROVE",
            ),
            created_at=utc_now_iso(),
        )
        outcome = self.client.evaluate_review_comment(
            run_id=self.run_id,
            candidate=self.cand,
            comment=comment,
            expected_review_request_id=OTHER_REQ_ID,
        )
        self.assertEqual(outcome.gate2_decision, Gate2Decision.APPROVED)
        self.assertTrue(outcome.is_hash_valid)
        self.assertFalse(outcome.requires_rereview)
        reviews = self.db.list_cloud_reviews(self.cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 1)

    def test_approve_with_critical_finding_treated_as_format_error(self) -> None:
        comment = RemoteComment(
            comment_id="rev-approve-critical",
            author="gemini-task-agent",
            body=_make_review_yaml(
                candidate_id=self.cand.candidate_id,
                patch_sha=self.patch_sha,
                review_request_id=VALID_REQ_ID,
                decision="APPROVE",
                findings=[
                    {
                        "severity": "critical",
                        "description": "Unresolved: patch breaks invariant",
                        "counterexample_or_evidence": "repro A",
                    }
                ],
            ),
            created_at=utc_now_iso(),
        )
        outcome = self.client.evaluate_review_comment(
            run_id=self.run_id,
            candidate=self.cand,
            comment=comment,
            expected_review_request_id=VALID_REQ_ID,
        )
        self.assertNotEqual(outcome.gate2_decision, Gate2Decision.APPROVED)
        self.assertEqual(outcome.gate2_decision, Gate2Decision.ERROR)
        self.assertFalse(outcome.is_hash_valid)
        self.assertIsNotNone(outcome.format_error)

    def test_latest_review_request_id_tracks_initial_and_format_repair(self) -> None:
        pr_id = self.client.ensure_review_pr(
            run_id=self.run_id,
            task_id="CAL-01",
            candidate=self.cand,
            spec_summary="Fix A.cs",
            head_branch=f"swarm/{self.run_id}",
            base_branch=f"swarm/base/{self.run_id}",
            patch_text=self.patch_text,
        )
        self.client.post_review_request(
            run_id=self.run_id,
            pr_id=pr_id,
            candidate=self.cand,
            patch_text=self.patch_text,
            reason="iter-1",
        )
        expected_initial = compute_idem_key(
            self.run_id,
            "POST_REVIEW_REQUEST",
            f"{self.cand.candidate_id}:{self.patch_sha[:12]}:iter-1",
        )
        self.assertEqual(
            self.client.latest_review_request_id(
                self.run_id, self.cand.candidate_id, self.patch_sha
            ),
            expected_initial,
        )
        self.assertIn(expected_initial, self.transport.list_comments(pr_id)[-1].body)

        self.client.post_format_repair_request(
            run_id=self.run_id,
            pr_id=pr_id,
            candidate=self.cand,
            attempt_no=1,
            error_detail="Malformed YAML",
        )
        expected_repair = compute_idem_key(
            self.run_id,
            "POST_FORMAT_REPAIR",
            f"{self.cand.candidate_id}:{self.patch_sha[:12]}:repair-1",
        )
        self.assertEqual(
            self.client.latest_review_request_id(
                self.run_id, self.cand.candidate_id, self.patch_sha
            ),
            expected_repair,
        )
        self.assertIn(expected_repair, self.transport.list_comments(pr_id)[-1].body)


if __name__ == "__main__":
    unittest.main()
