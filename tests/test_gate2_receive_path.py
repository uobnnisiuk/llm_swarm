"""Gate 2 receive-path tests (ADV-1, ADV-2, CG-04) using GitHubCLITransport with stubbed _gh."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import yaml

from orchestrator.cloud_review_client import (
    CloudReviewClient,
    GitHubCLITransport,
    PublishedBranchInfo,
    RemoteComment,
    ReviewFormatError,
    load_reviewer_allowlist,
    parse_structured_review_yaml,
)
from orchestrator.config import load_experiment_freeze
from orchestrator.db import SwarmDB, utc_now_iso
from orchestrator.execution_backend import LocalSubprocessBackend
from orchestrator.gate1_runner import Gate1Runner
from orchestrator.idempotency import embed_idem_marker
from orchestrator.llm_client import GenerationRequest, GenerationResponse, MockLLMClient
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
from orchestrator.state_machine import RunStateMachine
from orchestrator.sync_backup import LedgerSyncBackup
from scripts.snapshot_builder import build_stripped_tarball

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTECTED_FILE = REPO_ROOT / "config" / "protected_paths.txt"
FREEZE_FILE = REPO_ROOT / "config" / "experiment_freeze.yaml"
ALLOWLIST_FILE = REPO_ROOT / "config" / "reviewer_allowlist.yaml"


def _make_base_snapshot(base_dir: Path, task_id: str) -> tuple[Path, Path, Path]:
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
    return snaps, spec_path, profile_path


def _make_review_yaml(
    *,
    candidate_id: str,
    patch_sha: str,
    reviewer_model_id: str = "claude-reviewer",
    decision: str = "APPROVE",
    confidence: str = "high",
    evidence: Any = None,
    findings: list[dict[str, Any]] | None = None,
    token_usage: dict[str, int] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "schema_version": "v1",
        "target_candidate_id": candidate_id,
        "target_patch_sha256": patch_sha,
        "reviewer_model_id": reviewer_model_id,
        "decision": decision,
        "confidence": confidence,
        "findings": findings if findings is not None else [],
        "unresolved_questions": [],
    }
    if evidence is not None:
        payload["evidence"] = evidence
    if token_usage is not None:
        payload["token_usage"] = token_usage
    dumped = yaml.safe_dump(payload, sort_keys=False)
    return f"Review summary:\n\n```yaml\n{dumped}```\n"


class _FakeGHCLI:
    """Stub for GitHubCLITransport._gh returning gh-compatible JSON."""

    def __init__(
        self,
        orch_login: str,
        on_list_comments: Callable[[_FakeGHCLI, str], None] | None = None,
    ) -> None:
        self.orch_login = orch_login
        self.on_list_comments = on_list_comments
        self.prs: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self._pr_seq = 0
        self._comment_seq = 0
        self.posted_bodies: list[str] = []
        self._skip_next_view_hook = False
        self.in_gate2_polling = False

    def add_comment(self, pr_id: str, login: str, body: str) -> str:
        self._comment_seq += 1
        cid = f"IC_{self._comment_seq}"
        self.comments.setdefault(pr_id, []).append(
            {
                "id": cid,
                "author": {"login": login},
                "body": body,
                "createdAt": utc_now_iso(),
            }
        )
        return cid

    def __call__(self, *args: str) -> str:
        if args[:2] == ("pr", "list"):
            return json.dumps(
                [{"number": int(num), "body": pr["body"]} for num, pr in self.prs.items()]
            )
        if args[:2] == ("pr", "create"):
            body = ""
            title = ""
            if "--body" in args:
                body = args[args.index("--body") + 1]
            if "--title" in args:
                title = args[args.index("--title") + 1]
            self._pr_seq += 1
            pr_num = str(self._pr_seq)
            self.prs[pr_num] = {"title": title, "body": body}
            self.comments.setdefault(pr_num, [])
            return f"https://github.com/example-org/isolated-review/pull/{pr_num}\n"
        if args[:2] == ("pr", "comment"):
            pr_id = str(args[2])
            body = args[args.index("--body") + 1]
            self.add_comment(pr_id, self.orch_login, body)
            self.posted_bodies.append(body)
            self._skip_next_view_hook = True
            return (
                f"https://github.com/example-org/isolated-review/pull/{pr_id}"
                f"#issuecomment-{self._comment_seq}\n"
            )
        if args[:2] == ("pr", "view"):
            pr_id = str(args[2])
            if self._skip_next_view_hook:
                self._skip_next_view_hook = False
            elif self.has_review_request():
                self.in_gate2_polling = True
                if self.on_list_comments is not None:
                    self.on_list_comments(self, pr_id)
            return json.dumps({"comments": list(self.comments.get(pr_id, []))})
        raise AssertionError(f"Unexpected _gh invocation: {args!r}")

    def has_review_request(self) -> bool:
        return self.review_request_count() > 0

    def review_request_count(self) -> int:
        return sum(
            1 for body in self.posted_bodies if "Cloud Review Request" in body
        )

    def format_repair_count(self) -> int:
        return sum(
            1 for body in self.posted_bodies if "Review Format Repair Request" in body
        )


class _ReceivePathGitHubCLITransport(GitHubCLITransport):
    """GitHubCLITransport with a deterministic fake publish_candidate_branch for receive-path tests."""

    def __init__(self, isolated_repo: str) -> None:
        super().__init__(isolated_repo)
        self.published_branches: list[dict[str, Any]] = []

    def publish_candidate_branch(
        self,
        *,
        run_id: str,
        task_id: str,
        candidate: CandidateRecord,
        head_branch: str,
        base_branch: str,
        snapshot_tar: Path | None = None,
        patch_text: str | None = None,
        is_update: bool = False,
    ) -> PublishedBranchInfo:
        patch_sha = candidate.patch_sha256.lower()
        base_sha = hashlib.sha256(
            f"fake-base:{run_id}:{task_id}:{base_branch}".encode("utf-8")
        ).hexdigest()[:40]
        head_sha = hashlib.sha256(
            f"fake-head:{run_id}:{candidate.candidate_id}:{head_branch}:{patch_sha}".encode(
                "utf-8"
            )
        ).hexdigest()[:40]
        info = PublishedBranchInfo(
            head_branch=head_branch,
            base_branch=base_branch,
            base_commit_sha=base_sha,
            head_commit_sha=head_sha,
            pr_diff_sha256=patch_sha,
            sent_patch_sha256=patch_sha,
            is_update=is_update,
        )
        self.published_branches.append(
            {
                "run_id": run_id,
                "task_id": task_id,
                "candidate_id": candidate.candidate_id,
                "head_branch": head_branch,
                "base_branch": base_branch,
                "is_update": is_update,
                "info": info,
            }
        )
        return info


class TestGate2ReceivePath(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = SwarmDB(self.base / "state" / "swarm.db")
        self.db.initialize()
        self.sync = LedgerSyncBackup(self.base / "ledger_repo", self.db)
        self.sync.ensure_ledger_repo()
        self.snaps, self.spec_path, self.profile_path = _make_base_snapshot(
            self.base, "CAL-01"
        )
        self.db.upsert_task(
            TaskRecord(
                task_id="CAL-01",
                split="calibration",
                snapshot_sha="a" * 40,
                difficulty="M",
                difficulty_weight=3,
                spec_path=str(self.spec_path),
                gate1_profile_path=str(self.profile_path),
                hidden_eval_dir=str(self.base / "hidden_assets" / "CAL-01"),
            )
        )
        self.freeze_cfg = load_experiment_freeze(FREEZE_FILE)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _enqueue_g2_run(self, run_id: str) -> None:
        self.db.create_run(
            RunRecord(
                run_id=run_id,
                experiment_freeze_sha256="a" * 64,
                task_id="CAL-01",
                arm=Arm.G2_SINGLE_WITH_CLOUD.value,
                state=RunState.QUEUED.value,
            )
        )

    def _run_hookless_g2(
        self,
        *,
        run_id: str,
        orch_login: str,
        allowlist: dict[str, str],
        on_sleep: Callable[[int, _FakeGHCLI, str], None] | None = None,
        on_list_comments: Callable[[_FakeGHCLI, str, CandidateRecord], None] | None = None,
    ) -> tuple[RunRecord, _FakeGHCLI, list[float]]:
        self._enqueue_g2_run(run_id)
        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")

        def _handle_list_comments(gh: _FakeGHCLI, pr_id: str) -> None:
            if on_list_comments is None or not gh.has_review_request():
                return
            cands = self.db.list_candidates_for_run(run_id)
            if not cands:
                return
            on_list_comments(gh, pr_id, cands[-1])

        fake_gh = _FakeGHCLI(
            orch_login=orch_login,
            on_list_comments=_handle_list_comments,
        )
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist=allowlist,
        )
        sm = RunStateMachine(
            db=self.db,
            sync_backup=self.sync,
            freeze_cfg=self.freeze_cfg,
            llm_client=MockLLMClient(
                lambda req: GenerationResponse(
                    file_edits={"src/Solver.cs": "FIXED\n"},
                    prompt_tokens=100,
                    completion_tokens=20,
                    gpu_occupancy_sec=0.5,
                )
            ),
            gate1_runner=Gate1Runner(LocalSubprocessBackend(), PROTECTED_FILE),
            workdirs_root=self.base / f"workdirs_{run_id}",
            snapshots_dir=self.snaps,
            cloud_client=cloud_client,
            hooks=None,
        )

        real_sleep = time.sleep
        sleep_args: list[float] = []

        def _fake_sleep(sec: float) -> None:
            if fake_gh.in_gate2_polling:
                sleep_args.append(sec)
                if on_sleep is not None:
                    on_sleep(len(sleep_args), fake_gh, run_id)
                return
            real_sleep(sec)

        with (
            patch.object(transport, "_gh", side_effect=fake_gh),
            patch("orchestrator.state_machine.time.sleep", side_effect=_fake_sleep),
        ):
            result = sm.execute_run(run_id)
        return result, fake_gh, sleep_args

    def test_a_arbitrary_orch_login_and_delayed_approve(self) -> None:
        """(a) Self-post login is arbitrary (orch-bot); delayed APPROVE -> CLAIMED_VERIFIED."""
        state = {"stage": 0}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if state["stage"] == 0:
                # Also inject an unknown-ID self-like comment carrying swarm-idem marker;
                # ADV-1 requires excluding it even if its comment_id was never recorded.
                gh.add_comment(
                    pr_id,
                    "orch-bot",
                    embed_idem_marker("Orphaned self post", "a" * 24),
                )
                state["stage"] = 1
            elif state["stage"] == 1:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 2

        res, gh, _ = self._run_hookless_g2(
            run_id="run-a",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        cand = self.db.list_candidates_for_run("run-a")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(reviews[0].is_hash_valid, 1)
        self.assertEqual(gh.format_repair_count(), 0)

    def test_b_same_login_semi_auto_fallback(self) -> None:
        """(b) Orchestrator and manual reviewer share same login (allowlisted) -> CLAIMED_VERIFIED."""
        state = {"injected": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["injected"]:
                gh.add_comment(
                    pr_id,
                    "owner-login",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="gemini-task-agent",
                        decision="APPROVE",
                    ),
                )
                state["injected"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-b",
            orch_login="owner-login",
            allowlist={"owner-login": "gemini-task-agent"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        cand = self.db.list_candidates_for_run("run-b")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].reviewer_model_id, "gemini-task-agent")
        self.assertEqual(gh.format_repair_count(), 0)

    def test_c_genuinely_malformed_reply_triggers_format_repair(self) -> None:
        """(c) Malformed reply from allowlisted reviewer triggers format repair request."""
        state = {"malformed_sent": False, "approve_sent": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["malformed_sent"]:
                gh.add_comment(pr_id, "claude-reviewer-bot", "Looks good to me! LGTM!")
                state["malformed_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["approve_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["approve_sent"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-c",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(gh.format_repair_count(), 1)
        cand = self.db.list_candidates_for_run("run-c")[-1]
        self.assertEqual(len(self.db.list_cloud_reviews(cand.candidate_id)), 1)

    def test_d_stale_approve_mismatched_candidate_id_or_patch_hash_not_recorded_as_decision(
        self,
    ) -> None:
        """(d) APPROVE for old candidate_id or mismatched patch hash is not accepted as decision."""
        # Case 1: candidate_id mismatch (with matching patch hash)
        state1 = {"injected_for_requests": 0}

        def _on_list_comments_cand_mismatch(
            gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord
        ) -> None:
            req_count = gh.review_request_count()
            if req_count <= state1["injected_for_requests"]:
                return
            # Keep posting APPROVE targeting an older candidate_id until stale retries exhaust
            gh.add_comment(
                pr_id,
                "claude-reviewer-bot",
                _make_review_yaml(
                    candidate_id="cand-old-iter0-s1",
                    patch_sha=cand.patch_sha256,
                    reviewer_model_id="claude-reviewer",
                    decision="APPROVE",
                ),
            )
            state1["injected_for_requests"] = req_count

        res1, _, _ = self._run_hookless_g2(
            run_id="run-d1",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments_cand_mismatch,
        )
        self.assertEqual(res1.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        cand1 = self.db.list_candidates_for_run("run-d1")[-1]
        self.assertEqual(cand1.gate2_decision, Gate2Decision.STALE_HASH.value)
        self.assertTrue(
            all(r.is_hash_valid == 0 for r in self.db.list_cloud_reviews(cand1.candidate_id))
        )

        # Case 2: patch_sha256 mismatch (with matching candidate_id)
        state2 = {"injected_for_requests": 0}

        def _on_list_comments_hash_mismatch(
            gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord
        ) -> None:
            req_count = gh.review_request_count()
            if req_count <= state2["injected_for_requests"]:
                return
            gh.add_comment(
                pr_id,
                "claude-reviewer-bot",
                _make_review_yaml(
                    candidate_id=cand.candidate_id,
                    patch_sha="0" * 64,
                    reviewer_model_id="claude-reviewer",
                    decision="APPROVE",
                ),
            )
            state2["injected_for_requests"] = req_count

        res2, _, _ = self._run_hookless_g2(
            run_id="run-d2",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments_hash_mismatch,
        )
        self.assertEqual(res2.agent_verdict, AgentVerdict.BLOCKED_EXTERNAL.value)
        cand2 = self.db.list_candidates_for_run("run-d2")[-1]
        self.assertEqual(cand2.gate2_decision, Gate2Decision.STALE_HASH.value)
        self.assertTrue(
            all(r.is_hash_valid == 0 for r in self.db.list_cloud_reviews(cand2.candidate_id))
        )

    def test_e_non_allowlisted_login_and_model_mismatch_ignored(self) -> None:
        """(e) APPROVE from non-allowlisted login (or mismatched model_id) is not treated as review."""
        authorized_comment_id: dict[str, str] = {}
        state = {"stage": 0}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if state["stage"] == 0:
                # Unauthorized login submits well-formed APPROVE -> must be ignored
                gh.add_comment(
                    pr_id,
                    "untrusted-user",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 1
            elif state["stage"] == 1:
                # Allowlisted login submits wrong self-reported model_id -> must be invalidated
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="spoofed-model",
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 2
            elif state["stage"] == 2:
                # Allowlisted login submits valid APPROVE matching allowlist model_id
                authorized_comment_id["id"] = gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["stage"] = 3

        res, gh, _ = self._run_hookless_g2(
            run_id="run-e",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        cand = self.db.list_candidates_for_run("run-e")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        # Untrusted login is ignored (no record); allowlisted mismatch is recorded with
        # is_hash_valid=0 and routed to format repair; final valid APPROVE is accepted.
        self.assertEqual(len(reviews), 2)
        invalid_reviews = [r for r in reviews if r.is_hash_valid == 0]
        valid_reviews = [r for r in reviews if r.is_hash_valid == 1]
        self.assertEqual(len(invalid_reviews), 1)
        self.assertEqual(invalid_reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(len(valid_reviews), 1)
        self.assertEqual(valid_reviews[0].remote_comment_id, authorized_comment_id["id"])
        self.assertEqual(valid_reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(gh.format_repair_count(), 1)

    def test_f_poll_sleep_uses_configured_interval_without_clamping(self) -> None:
        """(f) time.sleep is called with configured poll_interval_sec (15.0, not clamped to 1.0)."""
        self.assertEqual(self.freeze_cfg.cloud_review.poll_interval_sec, 15.0)
        state = {"polls": 0, "injected": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            state["polls"] += 1
            if state["polls"] >= 2 and not state["injected"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["injected"] = True

        res, _, sleep_args = self._run_hookless_g2(
            run_id="run-f",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertGreaterEqual(len(sleep_args), 1)
        self.assertTrue(
            all(s == 15.0 for s in sleep_args),
            f"Expected all Gate 2 poll sleeps to be 15.0, got {sleep_args!r}",
        )

    def test_cg04_refute_empty_or_invalid_evidence_triggers_format_repair(self) -> None:
        """CG-04: REFUTE_HYPOTHESIS with empty/invalid evidence goes to format repair, not decision."""
        state = {"invalid_sent": False, "valid_sent": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["invalid_sent"]:
                # Empty evidence -> format error -> format repair request
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="REFUTE_HYPOTHESIS",
                        evidence="   ",
                    ),
                )
                state["invalid_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["valid_sent"]:
                # Valid non-empty evidence -> accepted as CLAIMED_REFUTED
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="REFUTE_HYPOTHESIS",
                        evidence="Counterexample: input X=-1 violates invariant Y in Solver.cs:12",
                    ),
                )
                state["valid_sent"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-refute",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )
        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_REFUTED.value)
        self.assertEqual(gh.format_repair_count(), 1)
        cand = self.db.list_candidates_for_run("run-refute")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].decision, "REFUTE_HYPOTHESIS")

    def test_cg04_strict_field_validation_rejects_whitespace_tabs_newlines_control_chars(
        self,
    ) -> None:
        """CG-04 / SR-05: parsed fields containing spaces, tabs, newlines, or control chars are rejected."""
        base_fields = {
            "schema_version": "v1",
            "target_candidate_id": "cand-1",
            "target_patch_sha256": "a" * 64,
            "reviewer_model_id": "claude-reviewer",
            "decision": "APPROVE",
            "confidence": "high",
        }
        tainted_cases = [
            ("target_candidate_id", "cand-1 "),
            ("target_candidate_id", "cand-1\t"),
            ("target_candidate_id", "cand-1\n"),
            ("target_patch_sha256", f" {'a' * 64}"),
            ("target_patch_sha256", f"{'a' * 64}\t"),
            ("decision", "APPROVE\n"),
            ("decision", " APPROVE"),
            ("decision", "APPROVE\x00"),
            ("decision", "APPROVE\x1b"),
            ("confidence", "high\t"),
            ("reviewer_model_id", "claude-reviewer\r"),
            ("schema_version", "v1 "),
        ]
        for field_name, bad_val in tainted_cases:
            payload = dict(base_fields)
            payload[field_name] = bad_val
            body = f"```yaml\n{yaml.safe_dump(payload, sort_keys=False)}```\n"
            with self.subTest(field=field_name, value=bad_val):
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)

        # Structurally invalid or missing REFUTE evidence values
        for bad_ev in (None, "", "   \t\n", [], {}, [123], 42, True):
            body = _make_review_yaml(
                candidate_id="cand-1",
                patch_sha="a" * 64,
                decision="REFUTE_HYPOTHESIS",
                evidence=bad_ev,
            )
            with self.subTest(bad_evidence=bad_ev):
                with self.assertRaises(ReviewFormatError):
                    parse_structured_review_yaml(body)

        # Allowlist YAML loads cleanly
        allowlist = load_reviewer_allowlist(ALLOWLIST_FILE)
        self.assertIsInstance(allowlist, dict)
        self.assertIn("gemini-task-agent", allowlist)

    def test_adv3_model_id_one_char_mismatch_routes_to_format_repair_and_persists(
        self,
    ) -> None:
        """ADV-3: allowlisted login with 1-char model_id mismatch persists raw/DB and returns format_error."""
        self._enqueue_g2_run("run-adv3-eval")
        cand = CandidateRecord(
            candidate_id="cand-run-adv3-eval-i1-s1",
            run_id="run-adv3-eval",
            iteration_no=1,
            worker_slot="qwen4-slot-1",
            patch_path="patches/cand-run-adv3-eval-i1-s1.patch",
            patch_sha256="b" * 64,
            gate1_passed=1,
            gate1_duration_sec=0.1,
            gate1_peak_rss_mib=12.0,
            gate2_decision=Gate2Decision.PENDING.value,
            disposition=CandidateDisposition.PENDING_GATE2.value,
            rejection_reason=None,
            created_at=utc_now_iso(),
        )
        self.db.insert_candidate(cand)

        transport = _ReceivePathGitHubCLITransport("example-org/isolated-review")
        cloud_client = CloudReviewClient(
            self.db,
            transport,
            self.sync.ledger_repo_dir,
            reviewer_allowlist={"claude-reviewer-bot": "claude-reviewer"},
        )
        raw_body = _make_review_yaml(
            candidate_id=cand.candidate_id,
            patch_sha=cand.patch_sha256,
            reviewer_model_id="claude-reviewe",  # 1-char mismatch
            decision="APPROVE",
            token_usage={"prompt_tokens": 500, "completion_tokens": 120},
        )
        comment = RemoteComment(
            comment_id="IC_mismatch_1",
            author="claude-reviewer-bot",
            body=raw_body,
            created_at=utc_now_iso(),
        )

        outcome = cloud_client.evaluate_review_comment(
            run_id="run-adv3-eval",
            candidate=cand,
            comment=comment,
            wait_time_sec=1.25,
        )

        self.assertTrue(outcome.is_authorized)
        self.assertTrue(outcome.is_model_mismatch)
        self.assertFalse(outcome.is_hash_valid)
        self.assertEqual(outcome.gate2_decision, Gate2Decision.ERROR)
        self.assertIsNotNone(outcome.format_error)
        self.assertIn("claude-reviewe", outcome.format_error or "")
        self.assertIn("claude-reviewer", outcome.format_error or "")
        self.assertIsNotNone(outcome.review_record)

        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].reviewer_model_id, "claude-reviewer")
        self.assertEqual(reviews[0].is_hash_valid, 0)
        self.assertEqual(reviews[0].remote_comment_id, "IC_mismatch_1")

        raw_path = self.sync.ledger_repo_dir / reviews[0].raw_review_path
        self.assertTrue(raw_path.is_file())
        self.assertEqual(raw_path.read_text(encoding="utf-8"), raw_body)

    def test_adv3_state_machine_posts_format_repair_on_model_id_mismatch(self) -> None:
        """ADV-3: 1-char model_id mismatch triggers 1 format repair via state machine and does not mix tokens."""
        state = {"mismatch_sent": False, "valid_sent": False}
        mismatch_body_holder: dict[str, str] = {}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["mismatch_sent"]:
                mismatch_body = _make_review_yaml(
                    candidate_id=cand.candidate_id,
                    patch_sha=cand.patch_sha256,
                    reviewer_model_id="claude-reviewe",  # 1-char mismatch
                    decision="APPROVE",
                    token_usage={"prompt_tokens": 999, "completion_tokens": 888},
                )
                mismatch_body_holder["body"] = mismatch_body
                gh.add_comment(pr_id, "claude-reviewer-bot", mismatch_body)
                state["mismatch_sent"] = True
            elif gh.format_repair_count() >= 1 and not state["valid_sent"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                        token_usage={"prompt_tokens": 120, "completion_tokens": 30},
                    ),
                )
                state["valid_sent"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-adv3-sm",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(gh.format_repair_count(), 1)
        repair_bodies = [
            b for b in gh.posted_bodies if "Review Format Repair Request" in b
        ]
        self.assertEqual(len(repair_bodies), 1)
        self.assertIn("claude-reviewe", repair_bodies[0])
        self.assertIn("claude-reviewer", repair_bodies[0])

        # Mismatched reply tokens (999/888) must not be mixed into run metrics
        self.assertEqual(res.cloud_prompt_tokens, 120)
        self.assertEqual(res.cloud_completion_tokens, 30)

        cand = self.db.list_candidates_for_run("run-adv3-sm")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 2)
        invalid_reviews = [r for r in reviews if r.is_hash_valid == 0]
        valid_reviews = [r for r in reviews if r.is_hash_valid == 1]
        self.assertEqual(len(invalid_reviews), 1)
        self.assertEqual(invalid_reviews[0].reviewer_model_id, "claude-reviewer")
        invalid_raw_path = self.sync.ledger_repo_dir / invalid_reviews[0].raw_review_path
        self.assertTrue(invalid_raw_path.is_file())
        self.assertEqual(
            invalid_raw_path.read_text(encoding="utf-8"),
            mismatch_body_holder["body"],
        )
        self.assertEqual(len(valid_reviews), 1)
        self.assertEqual(valid_reviews[0].reviewer_model_id, "claude-reviewer")

    def test_adv3_review_request_body_includes_expected_reviewer_model_id(self) -> None:
        """ADV-3: post_review_request body specifies expected reviewer_model_id; matching APPROVE unchanged."""
        state = {"injected": False}

        def _on_list_comments(gh: _FakeGHCLI, pr_id: str, cand: CandidateRecord) -> None:
            if not state["injected"]:
                gh.add_comment(
                    pr_id,
                    "claude-reviewer-bot",
                    _make_review_yaml(
                        candidate_id=cand.candidate_id,
                        patch_sha=cand.patch_sha256,
                        reviewer_model_id="claude-reviewer",
                        decision="APPROVE",
                    ),
                )
                state["injected"] = True

        res, gh, _ = self._run_hookless_g2(
            run_id="run-adv3-req",
            orch_login="orch-bot",
            allowlist={"claude-reviewer-bot": "claude-reviewer"},
            on_list_comments=_on_list_comments,
        )

        self.assertEqual(res.agent_verdict, AgentVerdict.CLAIMED_VERIFIED.value)
        self.assertEqual(gh.format_repair_count(), 0)
        request_bodies = [b for b in gh.posted_bodies if "Cloud Review Request" in b]
        self.assertEqual(len(request_bodies), 1)
        self.assertIn("reviewer_model_id", request_bodies[0])
        self.assertIn("claude-reviewer-bot", request_bodies[0])
        self.assertIn("claude-reviewer", request_bodies[0])

        cand = self.db.list_candidates_for_run("run-adv3-req")[-1]
        reviews = self.db.list_cloud_reviews(cand.candidate_id)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].is_hash_valid, 1)
        self.assertEqual(reviews[0].reviewer_model_id, "claude-reviewer")


if __name__ == "__main__":
    unittest.main()
